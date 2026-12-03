import unittest

from exact_profile_domain_capacity import RequiredCp
from exact_profile_owner_separation import separate_recipe_owners, separate_some_recipe_owners, separated_component_charge
from scheduler import HOUR


class OwnerSeparationTests(unittest.TestCase):
    def test_different_owners_increase_isolated_card_cover(self):
        requirements = {'first': {'shared', 'first-only'}, 'second': {'shared', 'second-only'}, 'other': {'outside'}}
        costs = {'shared': 8, 'first-only': 6, 'second-only': 5, 'outside': 2}
        result = separated_component_charge(requirements, costs, requirements, 'first', 'second')
        self.assertEqual((result['typeMountLowerMs'], result['distinctOwnerMountLowerMs']), (8, 11))
        requirements['other'].add('shared')
        self.assertIsNone(separated_component_charge(requirements, costs, requirements, 'first', 'second'))
        del requirements['second']
        self.assertIsNone(separated_component_charge(requirements, costs, requirements, 'first', 'second'))

    def test_same_owner_delays_carried_work_and_reuses_previous_idle(self):
        routes = [('pair', 0, {'A'}, [('CP1', 'first', 8*HOUR), ('CP2', 'second', HOUR)]),
                  ('target', 0, {'A'}, [('CP1', 'second', HOUR), ('BAKE', 'temperature', 3*HOUR),
                                        ('CP2', 'carried', HOUR)]),
                  ('flexible', 0, {'A', 'B'}, [('CP1', 'carried', 20*HOUR)])]
        jobs = {('pair', 0): RequiredCp('first', 8*HOUR, 3), ('pair', 1): RequiredCp('second', HOUR, 3),
                ('target', 0): RequiredCp('second', HOUR, 3), ('target', 2): RequiredCp('carried', HOUR, 1),
                ('flexible', 0): RequiredCp('carried', 20*HOUR, 5)}
        options = dict(routes=routes, jobs=jobs, domains={key: job.eligible for key, job in jobs.items()},
                       earliest={('target', 2): {'A1': 4*HOUR}}, machine_type=3,
                       recipe_carriers={'carried': 1}, idle=3*HOUR,
                       fixed={'A1': [(0, 2*HOUR)]}, movable={'A1': [(8*HOUR, 10*HOUR, HOUR)]},
                       origin=0, device_names=('A1', 'A2', 'B1'), quantum=HOUR)
        rule = ('A', 'first', 'second', 'carried')
        result = separate_recipe_owners(rule, regional_slack=6*HOUR, **options)
        self.assertEqual(result['earliestTargetStartIfSharedMs'], 14*HOUR)
        self.assertEqual(result['capacityLossIfSharedMs'], 10*HOUR)
        self.assertEqual(result['extraLossIfSharedMs'], 7*HOUR)
        self.assertIsNone(separate_recipe_owners(rule, regional_slack=7*HOUR, **options))
        self.assertIsNone(separate_recipe_owners(('A', 'second', 'first', 'carried'), regional_slack=0, **options))

    def test_ordered_pairs_propagate_a_joint_release_envelope(self):
        main = [('CP1', 'first', 4*HOUR), ('CP2', 'second', HOUR), ('CP3', 'third', 4*HOUR),
                ('CP4', 'fourth', HOUR), ('CP5', 'carried', HOUR)]
        routes = [('chain', 0, {'A'}, main), ('other', HOUR, {'A'}, [('CP1', 'third', 7*HOUR)])]
        jobs = {('chain', i): RequiredCp(recipe, duration, 1 if recipe == 'carried' else 3)
                for i, (_, recipe, duration) in enumerate(main)}
        jobs['other', 0] = RequiredCp('third', 7*HOUR, 3)
        starts = {key: {'A1': 0, 'A2': 0} for key in jobs}
        starts['other', 0] = {'A1': HOUR, 'A2': HOUR}
        starts['chain', 4] = {'A1': 0}
        parameters = dict(routes=routes, jobs=jobs, domains={key: job.eligible for key, job in jobs.items()},
                          earliest=starts, machine_type=3, recipe_carriers={'carried': 1}, idle=2*HOUR,
                          fixed={'A1': [(0, HOUR)]}, movable={}, origin=0, device_names=('A1', 'A2'), quantum=HOUR)
        rule = ('A', 'first', 'second', 'third', 'fourth', 'carried')
        proof = separate_some_recipe_owners(rule, regional_slack=11*HOUR, **parameters)
        self.assertEqual(proof['carriedStartLowerMs'], 15*HOUR)
        self.assertEqual(proof['capacityLossIfBothSharedMs'], 14*HOUR)
        self.assertEqual(proof['extraLossIfBothSharedMs'], 12*HOUR)
        self.assertIsNone(separate_some_recipe_owners(rule, regional_slack=12*HOUR, **parameters))


if __name__ == '__main__':
    unittest.main()
