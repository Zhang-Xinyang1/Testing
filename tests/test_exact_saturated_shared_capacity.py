"""Check device sharing and replay at a proved type budget."""

import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_saturated_shared_capacity import (PROFILE_SCOPE, _prepare, replay_saturated_assignment,
                                              saturated_joint_profile_selectors, saturated_shared_capacity,
                                              verify_saturated_joint_selection)
from scheduler import MIN


REGIONS = (('CP-A',), ('CP-A',))


def fixture(number):
    return data_for([(f'LOT{i}', f'R{i+1}', 'CP-A', 600) for i in range(number)],
                    machine_types=('CP-A', 'CP-A'),
                    fixed=[(0, 'initial-recipe', BEFORE, AFTER, False),
                           (1, 'initial-recipe', BEFORE, AFTER, False)])


def solve(data, threshold, card_prep=False):
    return saturated_shared_capacity(data, threshold=threshold, regions=REGIONS,
                                     wall_seconds=5, card_prep=card_prep)


class ExactSaturatedSharedCapacityTests(unittest.TestCase):
    def test_shared_entity_cap_rejects_three_individually_feasible_recipe_blocks(self):
        result = solve(fixture(3), 3)
        self.assertEqual(result['typeMaskReplay']['supportedTypeMasks'], 3)
        self.assertEqual(result['status'], 'INFEASIBLE')
        self.assertEqual(result['proof'], 'integer-shared-capacity-infeasible')
        self.assertEqual(result['monthlyChangeoversLowerBound'], 4)

    def test_feasible_allocation_replays_with_actual_recipe_and_mount_minutes(self):
        data = fixture(2)
        result = solve(data, 2, card_prep=True)
        self.assertIn(result['status'], ('FEASIBLE', 'OPTIMAL'))
        self.assertNotIn('monthlyChangeoversLowerBound', result)
        self.assertEqual(replay_saturated_assignment(data, result), {
            'introductions': 2, 'deviceLoadMs': {'M0': 840 * MIN, 'M1': 840 * MIN},
        })
        invalid = result | {'relaxedAssignment': [{'M0': 1}, {'M0': 1}]}
        with self.assertRaisesRegex(ValueError, 'device-month capacity'):
            replay_saturated_assignment(data, invalid)

    def test_no_saturation_constraint_without_the_type_only_proof(self):
        with self.assertRaisesRegex(ValueError, 'did not prove'):
            solve(fixture(2), 3)

    def test_same_card_component_is_charged_once_on_each_used_machine(self):
        data = data_for([('L1', 'R1', 'CP-A', 480), ('L2', 'R2', 'CP-A', 480)],
                        fixed=[(0, 'initial-recipe', BEFORE, AFTER, False)])
        for recipe in data['recipes']:
            recipe['cards'] = ['shared-card']
        result = solve(data, 2, card_prep=True)
        self.assertIn(result['status'], ('FEASIBLE', 'OPTIMAL'))
        self.assertEqual(replay_saturated_assignment(data, result)['deviceLoadMs'], {'M0': 1320 * MIN})

    def test_existing_type_requires_the_known_compatible_card(self):
        data = data_for([('L1', 'R1', 'CP-A', 60), ('L2', 'R2', 'CP-A', 60)],
                        fixed=[(0, 'R1', BEFORE, AFTER, False)])
        data['recipes'][0]['cards'] = ['different-card']
        result = solve(data, 1)
        self.assertEqual(result['proof'], 'integer-shared-capacity-infeasible')

    def test_type_cover_can_close_the_threshold_before_native_search(self):
        result = solve(fixture(2), 1)
        self.assertEqual(result['status'], 'INFEASIBLE')
        self.assertEqual(result['proof'], 'two-region-type-cover')
        self.assertNotIn('modelSha256', result)

    def test_joint_masks_are_replayed_with_the_assignment(self):
        data = fixture(2)
        prepared = _prepare(data, 2, REGIONS, False, use_joint_profiles=True)
        self.assertEqual(prepared.record['jointProfileCount'], 1)
        self.assertEqual(prepared.joint_masks, ((1, 1),))
        witness = prepared.record | {'relaxedAssignment': [{'M0': 1}, {'M1': 1}]}
        self.assertEqual(replay_saturated_assignment(data, witness)['introductions'], 2)

    def test_initial_card_idle_charges_only_open_time_before_its_first_possible_job(self):
        data = data_for([('L1', 'R1', 'CP-A', 60), ('L2', 'R2', 'CP-A', 60)],
                        fixed=[(0, 'R1', BEFORE, AFTER, False)])
        data['lots'][0][4] = '2026-09-01T06:00:00+08:00'
        data['pm'] = [{'eqp': 'M0', 'early': '2026-09-01', 'due': '2026-09-01', 'over': '2026-09-01',
                       'hours': 1, 'start': '2026-09-01T01:00:00+08:00'}]
        prepared = _prepare(data, 1, REGIONS, False, use_anchor_idle=True)
        self.assertEqual(prepared.anchor_idle, ((0, 'R1', 295 * MIN),))
        witness = prepared.record | {'relaxedAssignment': [{'M0': 1}, {'M0': 1}]}
        self.assertEqual(replay_saturated_assignment(data, witness)['deviceLoadMs'], {'M0': 535 * MIN})

    def test_fixed_selector_must_match_one_exact_row_and_is_scoped(self):
        data = fixture(2)
        listing = saturated_joint_profile_selectors(data, threshold=2, regions=REGIONS)
        selector, = listing['profiles']
        self.assertEqual(selector['typeMasks'], [1, 1])
        args = dict(threshold=2, regions=REGIONS)
        found = verify_saturated_joint_selection(data, selector=selector, **args)
        self.assertEqual(found['scope'], PROFILE_SCOPE)
        self.assertEqual(found['jointTableSha256'], listing['jointTableSha256'])
        self.assertEqual(found['fixedJointProfileIndex'], 1)
        self.assertNotIn('monthlyChangeoversLowerBound', found)
        for changed in (listing['profiles'], selector | {'typeMasks': [True, 1]},
                        selector | {'recipeOrder': list(reversed(selector['recipeOrder']))},
                        selector | {'profileSha256': '0'*64}):
            with self.assertRaises(ValueError):
                verify_saturated_joint_selection(data, selector=changed, **args)


if __name__ == '__main__':
    unittest.main()
