import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_weighted_changeover_bound import weighted_changeover_certificate


class WeightedChangeoverCertificateTests(unittest.TestCase):
    def test_physical_machine_count_limits_the_pure_capacity_of_one_recipe(self):
        data = data_for([('first', 'R1', 'CP-A', 15 * 60), ('second', 'R1', 'CP-A', 15 * 60)],
                        machine_types=('CP-A', 'CP-A'),
                        fixed=[(0, 'R0', BEFORE, AFTER, False), (1, 'R0', BEFORE, AFTER, False)])
        regions = [(('CP-A',), 1)]
        type_only = weighted_changeover_certificate(data, regions, through=2)
        physical = weighted_changeover_certificate(data, regions, through=2, machine_capacity=True)
        self.assertEqual(type_only['monthlyChangeoversLowerBound'], 1)
        self.assertEqual(physical['monthlyChangeoversLowerBound'], 2)
        self.assertFalse(physical['budgetComparisons'][-1]['excluded'])

    def test_shared_card_component_pays_first_mount_once_per_type(self):
        data = data_for([('first', 'R1', 'CP-A', 580), ('second', 'R2', 'CP-A', 580)],
                        fixed=[(0, 'R0', BEFORE, AFTER, False)])
        for recipe in data['recipes']:
            recipe['cards'] = ['shared']
        regions = [(('CP-A',), 3)]
        processing = weighted_changeover_certificate(data, regions, through=2)
        with_cards = weighted_changeover_certificate(data, regions, through=2, card_prep=True)
        self.assertEqual(processing['monthlyChangeoversLowerBound'], 2)
        self.assertFalse(processing['budgetComparisons'][-1]['excluded'])
        self.assertEqual(with_cards['monthlyChangeoversLowerBound'], 3)
        self.assertEqual(with_cards['budgetComparisons'][-1]['excessWeightedMs']
                         - processing['budgetComparisons'][-1]['excessWeightedMs'], 120 * 60_000 * 3)
        data['wip'][0]['card'] = 'shared'
        remounted = weighted_changeover_certificate(data, regions, through=2, card_prep=True)
        self.assertEqual(remounted['budgetComparisons'], processing['budgetComparisons'])
