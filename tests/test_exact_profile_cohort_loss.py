"""Check a regional deduction without classifying outside work as true idle."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_profile_cohort_loss import cohort_capacity_losses
from exact_profile_domain_capacity import RequiredCp


class CohortCapacityLossTests(unittest.TestCase):
    def test_only_regional_work_can_contribute_to_the_retained_state_prefix(self):
        late, early, outside = ('late', 0), ('early', 0), ('outside', 0)
        jobs = {late: RequiredCp('R', 5, 5), early: RequiredCp('R', 2, 5),
                outside: RequiredCp('R', 8, 6)}
        domains = {key: job.eligible for key, job in jobs.items()}
        earlier = {late: {'A': 0, 'C': 10}, early: {'A': 0, 'C': 0},
                   outside: {'B': 0, 'C': 0}}
        idle = {('C', 'R'): 1}
        deductions = cohort_capacity_losses(
            jobs, domains, earlier, device_order=('A', 'B', 'C'), type_masks={'A': 1, 'B': 2, 'C': 4},
            carried_states={'C': ('R', 'C1')}, fixed={'A': [], 'B': [], 'C': []}, appointments={},
            regions={1: 3, 5: 5}, true_idle=idle, quantum_ms=1)
        self.assertEqual(deductions[1]['additionalLossMs'], 0)
        self.assertEqual(deductions[5]['additionalLossMs'], 7)
        self.assertEqual(deductions[5]['remainingMs'], -2)
        witness, = deductions[5]['witnesses']
        self.assertEqual(witness['cohort'], [['late', 0]])
        self.assertEqual(witness['devices'][0]['otherProcessingUpperMs'], 8)
        self.assertEqual(idle, {('C', 'R'): 1})


if __name__ == '__main__':
    unittest.main()
