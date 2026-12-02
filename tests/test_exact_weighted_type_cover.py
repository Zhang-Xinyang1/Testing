"""Verify exact mask support separately from representative Pareto points."""

import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_weighted_type_cover import pareto_type_cover, replay_type_cover
from scheduler import MIN


REGIONS = (('CP-A',), ('CP-A', 'CP-B'))


def two_types():
    return data_for([('T', 'R1', 'CP-A;CP-B', 60)], machine_types=('CP-A', 'CP-B'),
                    fixed=[(0, 'R0', BEFORE, AFTER, False), (1, 'R0', BEFORE, AFTER, False)])


class WeightedTypeCoverTests(unittest.TestCase):
    def test_dominated_mask_stays_supported_when_fixed_and_replayed(self):
        data = two_types()
        result = pareto_type_cover(data, REGIONS, through=1, card_prep=False)
        self.assertEqual(result['supportedTypeMasks'], {'R1': [1, 2]})
        self.assertEqual(result['excludedTypeMasks'], {'R1': [3]})
        self.assertEqual(result['paretoRepresentatives'], [
            {'introductions': 1, 'regionLoadMs': [0, 180 * MIN], 'typeMasks': {'R1': 2}},
        ])
        self.assertEqual(replay_type_cover(data, result), {'R1': [1, 2]})
        with self.assertRaisesRegex(ValueError, 'complete replay'):
            replay_type_cover(data, result | {'supportedTypeMasks': {'R1': [2]}})

    def test_fixed_type_mask_fails_only_if_the_complete_capacity_check_fails(self):
        result = pareto_type_cover(two_types(), REGIONS, through=1, card_prep=False,
                                   type_capacity_upper_ms={'CP-A': 179 * MIN, 'CP-B': 180 * MIN})
        self.assertEqual(result['supportedTypeMasks'], {'R1': [2]})
        self.assertEqual(result['excludedTypeMasks'], {'R1': [1, 3]})

    def test_unused_ineligible_type_is_never_counted_as_actual_recipe_support(self):
        data = two_types()
        data['lots'][0][2] = 'CP-A'
        result = pareto_type_cover(data, REGIONS, through=2, card_prep=False)
        self.assertEqual(result['supportedTypeMasks'], {'R1': [1]})
        self.assertEqual(result['counts']['testedTypeMasks'], 1)

    def test_shared_mount_is_charged_once_across_fixed_recipe_atoms(self):
        data = data_for([('T', 'R1', 'CP-A', 100), ('U', 'R2', 'CP-A', 100)],
                        fixed=[(0, 'R0', BEFORE, AFTER, False)])
        for recipe in data['recipes']:
            recipe['cards'] = ['shared']
        regions = (('CP-A',), ('CP-A',))
        exact = pareto_type_cover(data, regions, through=2, type_capacity_upper_ms={'CP-A': 560 * MIN})
        self.assertEqual(exact['supportedTypeMasks'], {'R1': [1], 'R2': [1]})
        self.assertEqual(exact['paretoRepresentatives'][0]['regionLoadMs'], [560 * MIN, 560 * MIN])
        short = pareto_type_cover(data, regions, through=2, type_capacity_upper_ms={'CP-A': 560 * MIN - 1})
        self.assertFalse(short['hasRelaxedCover'])

    def test_guard_never_returns_an_incomplete_set_of_supported_masks(self):
        result = pareto_type_cover(two_types(), REGIONS, through=1, state_limit=1, card_prep=False)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIsNone(result['supportedTypeMasks'])
        self.assertNotIn('excludedTypeMasks', result)

    def test_joint_tables_keep_dominated_and_equal_load_mask_tuples(self):
        data = two_types()
        for regions in (REGIONS, (('CP-A', 'CP-B'), ('CP-A', 'CP-B'))):
            result = pareto_type_cover(data, regions, through=1, card_prep=False,
                                       joint_limit=10, exact_type_introductions=1)
            self.assertEqual(result['pureTypeIntroductionsLowerBound'], 1)
            self.assertEqual(len(result['paretoRepresentatives']), 1)
            self.assertEqual(result['jointRecipeOrder'], ['R1'])
            self.assertEqual(result['jointTypeMasks'], [[1], [2]])
            self.assertEqual(replay_type_cover(data, result), {'R1': [1, 2]})

    def test_joint_table_never_shows_a_truncated_or_unproved_list(self):
        too_small = pareto_type_cover(two_types(), REGIONS, through=1, card_prep=False, joint_limit=1)
        self.assertEqual(too_small['jointStatus'], 'INCOMPLETE')
        self.assertIsNone(too_small['jointTypeMasks'])
        slack = pareto_type_cover(two_types(), REGIONS, through=2, card_prep=False,
                                  joint_limit=10, exact_type_introductions=2)
        self.assertEqual(slack['jointStatus'], 'UNPROVED_TYPE_SATURATION')
        self.assertIsNone(slack['jointTypeMasks'])

    def test_joint_table_excludes_incompatible_combinations_of_supported_masks(self):
        data = data_for([('T', 'R1', 'CP-A;CP-B', 100), ('U', 'R2', 'CP-A;CP-B', 100)],
                        machine_types=('CP-A', 'CP-B'),
                        fixed=[(0, 'R0', BEFORE, AFTER, False), (1, 'R0', BEFORE, AFTER, False)])
        result = pareto_type_cover(data, (('CP-A',), ('CP-B',)), through=2, card_prep=False,
                                   type_capacity_upper_ms={'CP-A': 300 * MIN, 'CP-B': 300 * MIN},
                                   joint_limit=10, exact_type_introductions=2)
        self.assertEqual(result['supportedTypeMasks'], {'R1': [1, 2], 'R2': [1, 2]})
        self.assertEqual(result['jointTypeMasks'], [[1, 2], [2, 1]])


if __name__ == '__main__':
    unittest.main()
