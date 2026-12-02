"""Check capacity arithmetic and row scope without the native solver."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_profile_anchor_certificate import (
    EXCLUDED, OPEN, joint_profile_anchor_certificate, replay_joint_profile_anchor_certificate,
)
from exact_saturated_shared_capacity import PROFILE_SCOPE
from exact_typed_card_cover import minimum_card_mount
from scheduler import MIN
from test_exact_changeover_bound import AFTER, BEFORE, data_for


REGIONS = (('CP-A',), ('CP-A',))


def fixture(second_anchor=False):
    duration = 1000 if not second_anchor else 60
    fixed = [(0, 'R1', BEFORE, AFTER, False)]
    if second_anchor:
        fixed.append((1, 'R1', BEFORE, '2026-09-01T07:00:00+08:00', False))
    data = data_for([('L1', 'R1', 'CP-A', 60), ('L2', 'R2', 'CP-A', duration)],
                    machine_types=('CP-A',) * len(fixed), fixed=fixed)
    data['lots'][0][4] = '2026-09-01T06:00:00+08:00'
    return data


class ProfileAnchorCertificateTests(unittest.TestCase):
    def test_adds_nonoverlapping_terms_and_excludes_only_the_fixed_profile(self):
        data = fixture()
        certificate = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS)
        row, = certificate['profiles']
        self.assertEqual(row['outcome'], EXCLUDED)
        self.assertEqual(row['scope'], PROFILE_SCOPE)
        self.assertNotIn('monthlyChangeoversLowerBound', certificate)
        self.assertNotIn('monthlyChangeoversLowerBound', row)
        self.assertEqual(row['regions'][0], {
            'types': ['CP-A'], 'pureWorkMs': 1060 * MIN, 'newRecipePreparationMs': 120 * MIN,
            'cardComponentMountMs': 120 * MIN, 'anchoredIdleMs': 355 * MIN, 'necessaryLoadMs': 1655 * MIN,
            'capacityUpperMs': 1435 * MIN, 'excessMs': 220 * MIN,
        })
        self.assertEqual(replay_joint_profile_anchor_certificate(data, certificate), certificate)

    def test_potential_owner_with_zero_idle_is_part_of_the_minimum(self):
        certificate = joint_profile_anchor_certificate(fixture(second_anchor=True), threshold=1, regions=REGIONS)
        row, = certificate['profiles']
        self.assertEqual(row['outcome'], OPEN)
        self.assertEqual(row['regions'][0]['anchoredIdleMs'], 0)
        anchor, = certificate['anchorProvenance']
        self.assertEqual([device['idleMs'] for device in anchor['eligibleDevices']], [355 * MIN, 0])

    def test_replay_rejects_an_edited_threshold_capacity_or_result(self):
        data = fixture()
        certificate = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS)
        with self.assertRaisesRegex(ValueError, 'differs from the exact source replay'):
            replay_joint_profile_anchor_certificate(data, certificate | {'excludedProfileCount': 0})

    def test_capacity_equality_keeps_the_row_open(self):
        data = fixture()
        data['flows']['L2'][0][2] = 780
        certificate = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS)
        row, = certificate['profiles']
        self.assertEqual(row['outcome'], OPEN)
        self.assertEqual(row['regions'][0]['excessMs'], 0)

    def test_last_strict_monthly_grid_tick_excludes_an_equality_at_month_end(self):
        data = fixture()
        data['flows']['WIP0'] = [['CP1', 'R1', 60]]
        data['flows']['L2'][0][2] = 780
        original = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS)
        updated = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS, grid_prefix=True)
        self.assertEqual(updated['jointTableSha256'], original['jointTableSha256'])
        self.assertEqual((original['excludedProfileCount'], updated['excludedProfileCount']), (0, 1))
        clock = updated['gridPrefixCapacity']['clock']
        self.assertEqual(clock['quantumMs'], 5 * MIN)
        self.assertEqual(updated['gridPrefixCapacity']['lastMonthlyFinishMs'], clock['monthEndMs'] - 5 * MIN)
        self.assertEqual(updated['profiles'][0]['regions'][0]['excessMs'], 5 * MIN)
        self.assertEqual(replay_joint_profile_anchor_certificate(data, updated), updated)

    def test_initial_card_does_not_make_an_entire_connected_component_free(self):
        data = fixture()
        data['flows']['L2'][0][2] = 800
        data['recipes'][0]['cards'].append('Link')
        data['recipes'][1]['cards'].append('Link')
        data['cardSetupMinutes'] = {'Link': 200}
        old = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS)
        stronger = joint_profile_anchor_certificate(data, threshold=1, regions=REGIONS, typed_card_cover=True)
        self.assertEqual(old['profiles'][0]['outcome'], OPEN)
        self.assertEqual(stronger['profiles'][0]['outcome'], EXCLUDED)
        result = stronger['profiles'][0]['regions'][0]
        self.assertEqual(result['legacyCardComponentMountMs'], 0)
        self.assertEqual(result['typedCardMountMs'], 120 * MIN)
        self.assertEqual(result['excessMs'], 20 * MIN)
        self.assertEqual(replay_joint_profile_anchor_certificate(data, stronger), stronger)

    def test_shared_card_requirements_charge_only_the_cheapest_cover(self):
        requirements = {'R': {'A', 'B'}, 'S': {'B', 'C'}, 'T': {'C'}}
        costs = {'A': 3, 'B': 7, 'C': 2}
        self.assertEqual(minimum_card_mount(requirements, costs, {'R', 'S', 'T'}), 5)


if __name__ == '__main__':
    unittest.main()
