"""Small cases for saturated regional and single-owner capacity propagation."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_profile_domain_capacity import RequiredCp, tighten_profile_capacity


class ProfileDomainCapacityTests(unittest.TestCase):
    def test_removes_regions_only_for_a_whole_extra_unforced_operation(self):
        jobs = {'forced': RequiredCp('R', 2, 1), 'flexible': RequiredCp('S', 3, 3),
                'exact_fit': RequiredCp('T', 2, 3)}
        domains, history, conflict = tighten_profile_capacity(
            jobs, {key: row.eligible for key, row in jobs.items()}, [(1, 4, 0)], (1, 2), {},
            {row.recipe: (20, 20) for row in jobs.values()})
        self.assertIsNone(conflict)
        self.assertEqual(domains, {'forced': 1, 'flexible': 2, 'exact_fit': 3})
        self.assertEqual([round_['tightenedOperations'] for round_ in history], [1, 0])

    def test_two_forced_operations_of_a_new_state_must_use_one_owner(self):
        jobs = {'first': RequiredCp('R', 4, 3), 'second': RequiredCp('R', 4, 3)}
        domains = {key: row.eligible for key, row in jobs.items()}
        _, _, conflict = tighten_profile_capacity(jobs, domains, [], (3,), {}, {'R': (6, 6)})
        self.assertEqual(conflict['reason'], 'single-owner-capacity')
        result, _, conflict = tighten_profile_capacity(jobs, domains, [], (3,), {'R': 3}, {'R': (6, 6)})
        self.assertIsNone(conflict)
        self.assertEqual(result, domains)


if __name__ == '__main__':
    unittest.main()
