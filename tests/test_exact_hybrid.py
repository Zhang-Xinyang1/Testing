"""Acceptance gates for the offline CP/GA production solver."""

from copy import deepcopy
import json
import multiprocessing as mp
from pathlib import Path
from random import Random
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_campaign_hint import generate_campaign_hint
from exact_hybrid import PROFILES, SEEDS, _Search, _offspring, _repair, solve_hybrid
from optimizer import overall_objective
from test_exact_campaign_hint import _campaign_input
from test_exact_scheduler import DATE, data_for, ortools


class HybridTest(unittest.TestCase):
    def setUp(self):
        self.data = _campaign_input()
        self.search = _Search(self.data, {'bakeWindowHours': 0}, 20)

    def decode(self, i=0):
        profile = SEEDS[i]
        return self.search.decode(profile, *self.search.campaign.dispatch(PROFILES[profile]))

    def test_first_parent_reproduces_r2_without_changing_input(self):
        before = deepcopy(self.data)
        r2 = generate_campaign_hint(self.data, dict(bakeWindowHours=0), profile=SEEDS[0])
        candidate = self.decode()
        self.assertEqual(r2['cpTasks'], candidate['cpTasks'])
        self.assertEqual(overall_objective(r2), self.search.best_rank)
        self.assertEqual(self.data, before)

    def test_crossover_is_seeded_and_preserves_eligibility_and_fixed_bake_wait(self):
        self.decode()
        self.decode(2)
        parents = self.search.parents
        child = _offspring(parents, (0,), Random(77), 2)
        self.assertEqual(child, _offspring(parents, (0,), Random(77), 2))
        policy, window, kind = child
        self.assertEqual(window, 0)
        self.assertEqual(kind, 'crossover-mutation')
        self.assertEqual(policy['_campaignCpTypes'], parents[0].policy['_campaignCpTypes'])
        self.assertIsNotNone(self.search.decode('child', policy, window))

    def test_reject_wrong_input_missing_lots_incorrect_score_and_rule_violations(self):
        base = self.decode()
        for key, value in [('inputSha256', 'foreign'), ('unscheduledLots', 1), ('completedWafers', 9999)]:
            plan = deepcopy(base)
            plan['changeovers' if key == 'inputSha256' else 'metrics'][key] = value
            self.assertIsNone(self.search.consider(key, plan))
        with patch('exact_hybrid.inspect_run', return_value=([{'code': 'R01'}], 3)):
            self.assertIsNone(self.search.consider('invalid', base))
        self.assertIs(self.search.best, base)
        self.assertEqual(self.search.selected, SEEDS[0])

    def test_repair_stamps_the_final_render(self):
        self.decode()
        parent = self.search.parents[0]

        def rerender(plan, context, settings):
            plan['changeovers'].pop('inputSha256', None)
            return plan

        with patch('exact_hybrid.apply_cp_delivery_stages', side_effect=rerender):
            plan = _repair(self.search.campaign.data, self.search.options, parent.policy, parent.window)
        self.assertIsNotNone(self.search.consider('repair', plan))
        self.assertEqual(plan['changeovers']['inputSha256'], self.search.campaign.fingerprint)

    def test_timeout_and_restricted_optimum_keep_audited_incumbent(self):
        base = self.decode()
        with patch('exact_hybrid._bounded', side_effect=mp.TimeoutError):
            self.assertIsNone(self.search.optional('no-time', None, (), .01))
        self.assertIs(self.search.best, base)
        self.search.consider('fixed', base, cp=dict(mode='fixed-order', boundScope='fixed',
                                                    optimal=True, stages=[]))
        self.assertFalse(self.search.proven)
        self.assertIsNone(self.search.consider('timeout', None))
        self.assertIs(self.search.best, base)

    def test_invalid_budget_rejected(self):
        for duration in (0, -1, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                solve_hybrid(self.data, wall_seconds=duration)

    @unittest.skipIf(ortools is None, 'Requires OR-Tools')
    def test_full_proof_on_small_input_and_json_export(self):
        data = data_for({'A': [['CP1', 'R', 30]], 'B': [['CP1', 'S', 30]]},
                        [('A', 1, DATE), ('B', 1, DATE)])
        # Exercise production GA and repair in-process here. ZIP smoke tests cover Windows spawn.
        with patch('exact_hybrid._bounded', side_effect=lambda f, args, seconds: f(*args)):
            result = solve_hybrid(data, wall_seconds=20)
        self.assertEqual(result['score']['completedWafers'], 2)
        self.assertEqual(result['productionAudit']['hardViolations'], [])
        self.assertEqual(result['hybridSearch']['selected'], 'full-cp')
        self.assertTrue(result['optimal'])
        self.assertEqual(len(result['stages']), 5)
        self.assertEqual(result['rank'], max(
            (c['score']['completedWafers'], -c['score']['monthlyChangeovers'],
             -c['score']['wholeChangeovers'], -c['score']['lastLotEndMs'], -c['score']['occupiedThroughMs'])
            for c in result['hybridSearch']['candidates'] if c['accepted']))
        json.dumps(result, allow_nan=False)


if __name__ == '__main__':
    unittest.main()
