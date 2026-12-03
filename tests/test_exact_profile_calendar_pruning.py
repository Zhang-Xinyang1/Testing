"""Exercise original-source replay and surviving machine domains."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_profile_anchor_certificate import OPEN
from exact_profile_calendar_pruning import joint_profile_calendar_certificate, replay_joint_profile_calendar_certificate
from test_exact_changeover_bound import AFTER, BEFORE, data_for


class ProfileCalendarPruningTests(unittest.TestCase):
    def test_empty_card_identifier_is_not_charged_as_a_known_mount(self):
        data = data_for([('L1', 'R1', 'CP-A', 60)], fixed=[(0, 'R0', BEFORE, AFTER, False)])
        data['recipes'][0]['cards'].append('')
        with self.assertRaisesRegex(ValueError, 'named production needle-card choices'):
            joint_profile_calendar_certificate(data, threshold=1, regions=(('CP-A',), ('CP-A',)))

    def test_propagation_replays_and_keeps_the_only_qualified_physical_owner(self):
        data = data_for([('L1', 'R1', 'CP-A', 60)], fixed=[(0, 'R0', BEFORE, AFTER, False)])
        data['flows']['WIP0'] = [['CP1', 'R0', 60]]
        data['recipes'].append({'recipe': 'R0', 'cards': ['R0-card']})
        result = joint_profile_calendar_certificate(data, threshold=1, regions=(('CP-A',), ('CP-A',)),
                                                    include_domains=True)
        profile, = result['profiles']
        self.assertEqual(profile['outcome'], OPEN)
        self.assertEqual(profile['operationMachineDomains'], [['LOT-000001', 0, ['M0']]])
        self.assertEqual(replay_joint_profile_calendar_certificate(data, result), result)
        with self.assertRaisesRegex(ValueError, 'differs from its original-input replay'):
            replay_joint_profile_calendar_certificate(data, result | {'excludedProfileCount': 1})


if __name__ == '__main__':
    unittest.main()
