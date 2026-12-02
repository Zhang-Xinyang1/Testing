from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

from exact_joint_profile_queue import load_pinned_input, partition_plan
from exact_joint_profile_identity import joint_profile_identity, require_joint_profile
from run_exact_joint_profile_sweep import profile_order


class JointProfileQueueTests(unittest.TestCase):
    def setUp(self):
        self.cover = dict(jointStatus='COMPLETE', inputSha256='example', through=3, typeOrder=['A', 'C'],
                          jointRecipeOrder=['R', 'S'], jointTypeMasks=[[1, 2], [2, 1], [3, 2]])

    def test_each_row_reaches_one_leaf_and_identity_is_replayable(self):
        decisions, leaves = partition_plan(self.cover)
        self.assertEqual(len(decisions), 2)
        self.assertEqual(len(leaves), 3)
        for row in self.cover['jointTypeMasks']:
            node = 'root'
            while node in decisions:
                decision = decisions[node]
                column = self.cover['jointRecipeOrder'].index(decision['recipe'])
                bit = 1 << self.cover['typeOrder'].index(decision['machineType'])
                node += '/1' if row[column] & bit else '/0'
            self.assertEqual(require_joint_profile(self.cover, leaves[node]), row)

    def test_incomplete_tables_and_full_hashes_for_unknown_rows_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'complete nonempty'):
            partition_plan(dict(self.cover, jointStatus='INCOMPLETE'))
        forged = joint_profile_identity(self.cover, [3, 3])
        with self.assertRaisesRegex(ValueError, 'does not match'):
            require_joint_profile(self.cover, forged)
        moved = joint_profile_identity(dict(self.cover, through=4), [3, 2])
        with self.assertRaisesRegex(ValueError, 'does not match'):
            require_joint_profile(self.cover, moved)

    def test_pinned_inputs_accept_the_frozen_payload_wrapper(self):
        source = dict(meta=dict(start='2026-09-01', days=1), lots=[], wip=[])
        settings = dict(input={'path': 'frozen'}, options=None)
        with patch('exact_joint_profile_queue._load_verified', return_value={'input': source, 'options': {'seed': 7}}):
            data, options = load_pinned_input(settings)
        self.assertEqual(data['meta'], source['meta'])
        self.assertEqual(options, {'seed': 7})

    def test_sweep_prioritizes_tighter_profiles_without_dropping_any(self):
        profiles = {f'node/{index}': joint_profile_identity(self.cover, row)
                    for index, row in enumerate(self.cover['jointTypeMasks'])}
        capacity = dict(regionalUpperMs=[10, 20], profiles=[dict(masks={'S': 2, 'R': 1}, regionLoadMs=[5, 15]),
                                                          dict(masks={'S': 2, 'R': 3}, regionLoadMs=[9, 17])])
        self.assertEqual(profile_order(profiles, capacity), ['node/1', 'node/2', 'node/0'])
