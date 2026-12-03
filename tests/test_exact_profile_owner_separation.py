import unittest

from exact_profile_domain_capacity import RequiredCp
from exact_profile_owner_separation import separate_recipe_owners, separated_component_charge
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


if __name__ == '__main__':
    unittest.main()
