import copy
import json
import random
import unittest
from unittest.mock import patch

from test_scheduler import fixture
from diagnostics import inspect_run
from optimizer import _late_lot_credits, _month_end_polish, objective, overall_objective, search_schedules
from schedule_ranking import rank, signed_changes
from scheduler import DAY, parse_date, run


def congested_case():
    data = fixture(12)
    data['meta']['days'] = 4
    data['mps'] = [{'ppn': p, 'platform': 'A;B', 'mps': 100} for p in 'PQR']
    data['flows'] = {
        p: [['CP1', 'R', before], ['BAKE', '210C24H', None], ['CP2', 'R', after]]
        for p, before, after in [('P', 90, 10), ('Q', 60, 90), ('R', 90, 60)]}
    for index, lot in enumerate(data['lots']):
        lot[1] = 'PQR'[index // 4]
    return data


class OptimizerTests(unittest.TestCase):
    def test_overall_order_uses_both_switch_counts_after_total_output(self):
        self.assertGreater(rank(101, 90, 120, 400, 500), rank(100, 1, 1, 2, 3))
        self.assertGreater(rank(100, 8, 40, 400, 500), rank(100, 9, 20, 2, 3))
        self.assertGreater(rank(100, 8, 39, 400, 500), rank(100, 8, 40, 2, 3))
        before, after = {'P': 60, 'Q': 40}, {'P': 55, 'Q': 50}
        self.assertEqual(signed_changes(before, after), {'P': -5, 'Q': 10})
        self.assertGreater(rank(sum(after.values()), 14, 20, 90, 95), rank(sum(before.values()), 8, 10, 80, 85))

    def test_overall_ranking_keeps_a_feasible_charged_candidate_after_local_failure(self):
        data = congested_case()
        options = {'optimizationObjective': 'overall-mps', 'evaluationBudget': 6,
                   'gaCpBlocks': False, 'gaCp1DeadlineRefinement': True}
        with patch('scheduler.apply_cp_delivery_stages', side_effect=RuntimeError('local graph failure')):
            result = run(data, options)
        opt = result['optimization']
        self.assertEqual(opt['objective'], 'overall-mps')
        self.assertEqual(opt['overallComparison']['rawDraftFallback'], 'post-processing-error')
        self.assertGreaterEqual(overall_objective(result), max(tuple(row['overallRankKey'])
                                for row in result['trials'] if row.get('overallRank')))
        self.assertEqual(opt['evaluations'], 6)
        self.assertEqual(opt['totalDecodes'], 7)
        self.assert_feasible(data, result)
    def assert_feasible(self, data, result):
        findings, _ = inspect_run({'input': data, 'result': result})
        self.assertFalse([f for f in findings if f['code'].startswith('R')], findings)
        for lot in result['lots']:
            if not lot.get('unscheduledReason'):
                self.assertEqual(len(lot['routeTasks']), len(data['flows'][lot['prod']]))
        self.assertEqual(result['metrics']['completedWafers'],
                         sum(p['completed'] for p in result['productStats']))

    def test_operations_can_use_different_groups_when_no_group_supports_whole_route(self):
        data = fixture(1)
        data['recipes'].append({'recipe': 'R2', 'cards': ['C2']})
        data['flows']['P'] = [['CP1', 'R', 10], ['BAKE', '210C24H', None],
                             ['CP2', 'R2', 10]]
        data['constraints'] = [{'eqp': 'M1', 'recipe': 'R2'},
                               {'eqp': 'M2', 'recipe': 'R'}]
        baseline = run(data, {'algorithm': 'greedy'})
        result = run(data)
        self.assertEqual(baseline['metrics']['unscheduledLots'], 1)
        self.assertEqual(result['metrics']['completedWafers'], 25)
        self.assertEqual([task['machine'] for task in result['cpTasks']], ['M1', 'M2'])
        self.assert_feasible(data, result)

    def test_local_search_improves_over_all_initial_policies(self):
        data = congested_case()
        initial = run(data, {'algorithm': 'search', 'searchIterations': 0})
        improved = run(data, {'algorithm': 'search'})
        self.assertGreater(objective(improved), objective(initial))
        self.assertGreater(improved['metrics']['completedWafers'],
                           initial['metrics']['completedWafers'])
        self.assertTrue(any(t['accepted'] and t['phase'] == 'local-search'
                            for t in improved['trials']))
        self.assert_feasible(data, improved)

    def test_search_keeps_baseline_and_constraints_on_varied_inputs(self):
        for seed in range(8):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                data = congested_case()
                data['meta']['days'] = rng.choice([3, 5, 8])
                for ops in data['flows'].values():
                    ops[0][2] = rng.choice([10, 30, 60])
                    ops[2][2] = rng.choice([10, 30, 90])
                data['pm'] = [{'eqp': 'M1', 'early': '2026-09-02',
                               'due': '2026-09-02', 'over': '2026-09-03', 'hours': 8}]
                data['borrow'] = [{'eqp': 'M2', 'date': '2026-09-01', 'hours': 2}]
                data['wip'] = [{'lotId': 'L0', 'eqp': 'M1', 'card': 'C1',
                                'start': '2026-09-01', 'end': '2026-09-01T03:00:00+08:00'}]
                baseline = run(data, {'algorithm': 'greedy'})
                result = run(data)
                self.assertGreaterEqual(objective(result), objective(baseline))
                self.assert_feasible(data, result)

    def test_duplicate_ids_stay_independent_and_search_is_reproducible(self):
        data = congested_case()
        for lot in data['lots']:
            lot[0] = lot[1] + '-vendor'
        before = copy.deepcopy(data)
        options = {'searchIterations': 5}
        first = run(data, options)
        second = run(data, options)
        self.assertEqual(data, before)
        self.assertEqual(options, {'searchIterations': 5})
        self.assertEqual(first['cpTasks'], second['cpTasks'])
        self.assertEqual(first['trials'], second['trials'])
        for result in (first, second):
            self.assertGreaterEqual(result['optimization']['cpBlockReassignment'].pop('runtimeMs'), 0)
        self.assertEqual(first['optimization'], second['optimization'])
        self.assertEqual(len({lot['key'] for lot in first['lots']}), 12)
        self.assertEqual(len({task['lotKey'] for task in first['cpTasks']}), 12)
        json.dumps(first, allow_nan=False)
        self.assert_feasible(data, first)

    def test_partial_ga_refines_only_the_final_candidate(self):
        data = congested_case()
        data['meta']['days'] = 6
        data['recipes'].extend([{'recipe': 'R2', 'cards': ['C1']}, {'recipe': 'R3', 'cards': ['C2']}])
        for ops, initial, final in zip(data['flows'].values(), ('R', 'R2', 'R3'), ('R3', 'R', 'R2')):
            ops[0][1], ops[-1][1] = initial, final

        for seed, move in ((15, 'favor-remaining-work'), (60, 'increase-recipe-continuity')):
            with self.subTest(seed=seed):
                options = {'evaluationBudget': 12, 'seed': seed}
                original = run(data, dict(options, gaRefinement=False))
                refined = run(data, options)
                self.assertEqual(original['trials'][:-1], refined['trials'][:-1])
                self.assertNotEqual(original['trials'][-1]['phase'], 'ga-refinement')
                self.assertEqual(refined['trials'][-1]['phase'], 'ga-refinement')
                self.assertEqual(refined['trials'][-1]['move'], move)
                self.assertEqual(refined['optimization']['evaluations'], 12)
                self.assertEqual(refined['optimization']['decodes'], 13)
                self.assertEqual(refined['metrics']['totalWafers'], 300)
                self.assertGreaterEqual(objective(refined), objective(original))
                self.assert_feasible(data, refined)

    def test_staggered_refinement_preserves_named_products_and_does_not_add_a_decode(self):
        data = congested_case()
        start = parse_date(data['meta']['start'])
        month_end = start + 4 * DAY
        reference = (100, 50, 50)
        for budget, trial, expected, reason in (
                (12, (100, 75, 50, 1, 2), True, None),
                (12, (75, 75, 75, 1, 2), False, 'delivery-decreased'),
                (12, (100, 75, 50, 1, 4), False, 'whole-schedule-changeovers-increased'),
                (12, (100, 75, 50, 2, 2), False, 'no-monthly-changeover-improvement'),
                (13, (100, 80, 55, 1, 2), True, None),
                (13, (100, 75, 55, 1, 2), False, 'delivery-decreased')):
            with self.subTest(trial=trial, budget=budget):
                dual = budget == 13
                replays = []

                def simulate(_data, options, policy):
                    replays.append(options['explainChanges'])
                    affinity = policy.get('recipeAffinity') if policy else None
                    if affinity == 0.17 and dual:
                        predicted, monthly, whole = (75, 80, 50), 3, 4
                    elif policy and 'lotBias' in policy:
                        self.assertEqual(policy['lotBias'], {} if dual else {'LOT-000002': 0.20})
                        self.assertEqual(affinity, 0.30 if dual else 0.25)
                        predicted, monthly, whole = trial[:3], trial[3], trial[4]
                    else:
                        predicted, monthly, whole = reference if policy else (50, 50, 50), 2, 3
                    return {
                        'start': start, 'monthEnd': month_end,
                        'productStats': [
                            {'ppn': p, 'predicted': n, 'mps': 100, 'rate': n / 100}
                            for p, n in zip('PQR', predicted)],
                        'lots': [
                            {'key': 'LOT-000001', 'prod': 'P', 'wafer': 25, 'complete': start + DAY,
                             'release': '2026-09-01', 'routeTasks': []},
                            {'key': 'LOT-000002', 'prod': 'Q', 'wafer': 25, 'complete': month_end,
                             'release': '2026-09-02', 'routeTasks': []}],
                        'metrics': {'totalWafers': 300, 'completedWafers': sum(predicted),
                                    'minProductRate': min(predicted) / 100,
                                    'meanProductRate': sum(predicted) / 300,
                                    'unscheduledLots': 0, 'completedMonth': 1,
                                    'changeovers': monthly, 'preparationWindowMinutes': 0},
                        'machines': [{'initialRecipe': 'A', 'initialCard': 'C', 'wip': [], 'tasks': [
                            {'start': start + index + (0 if index <= monthly else 4 * DAY),
                             'recipe': 'AB'[index % 2], 'card': 'C', 'setup': 0,
                             'setupCategory': 'recipe-only' if index else 'unchanged'}
                            for index in range(whole + 1)]}],
                    }

                result = search_schedules(data, {'evaluationBudget': budget, 'gaDualReference': dual}, [0], simulate)
                opt = result['optimization']
                self.assertEqual((opt['evaluations'], opt['decodes']), (budget, budget + 1))
                self.assertEqual(replays, [False] * budget + [True])
                phase = 'ga-dual-delivery' if dual else 'ga-delivery'
                self.assertEqual(result['trials'][-1]['phase'], phase)
                self.assertEqual(result['trials'][-1]['accepted'], expected)
                comparison = opt['deliveryComparison']
                self.assertEqual((comparison['referenceTrial'], comparison['candidateTrial']), (2, budget))
                if dual:
                    self.assertEqual(result['trials'][-2]['phase'], 'ga-reference')
                    self.assertFalse(result['trials'][-2]['accepted'])
                    self.assertIsNone(comparison['rejection'])
                    self.assertEqual(comparison['additionalReference']['referenceTrial'], 12)
                    self.assertEqual(comparison['additionalReference']['rejection'], reason)
                else:
                    self.assertEqual(comparison['rejection'], reason)
                self.assertEqual(comparison['selected'], expected)
                self.assertEqual(opt['selectedTrial'], budget if expected else 2)
                self.assertEqual(tuple(p['predicted'] for p in result['productStats']),
                                 trial[:3] if expected else reference)

    def test_month_end_trial_uses_one_slot_and_protects_incumbent_delivery(self):
        data = congested_case()
        data['lots'][1][4] = '2026-09-02'
        start = parse_date(data['meta']['start'])
        end = start + 4 * DAY
        reference = (100, 50, 50)
        for row, reason in (
                ((100, 75, 50, 2, 3), None),
                ((100, 50, 50, 1, 3), None),
                ((75, 75, 75, 1, 2), 'delivery-decreased'),
                ((100, 75, 50, 1, 4), 'whole-schedule-changeovers-increased')):
            with self.subTest(row=row):
                decodes = []

                def simulate(_data, options, policy):
                    tails = policy.get('monthEndRouteTailMs') if policy else None
                    decodes.append((options['explainChanges'], tails is not None))
                    predicted = reference if policy else (75, 40, 40)
                    monthly, whole = 2, 3
                    if tails is not None:
                        self.assertEqual(tails, {('L', 0): DAY})
                        self.assertEqual(policy['lateRecipeAffinityFrom'], end - DAY)
                        self.assertEqual(policy['lateRecipeAffinity'], 0.25)
                        predicted, monthly, whole = row[:3], row[3], row[4]
                    return {
                        'start': start, 'monthEnd': end,
                        'productStats': [{'ppn': p, 'predicted': n, 'mps': 100, 'rate': n / 100}
                                         for p, n in zip('PQR', predicted)],
                        'lots': [{'key': 'L', 'prod': 'P', 'wafer': 25, 'complete': start + DAY,
                                  'release': '2026-09-01', 'routeTasks': [
                                      {'opIndex': 0, 'step': 'CP1', 'start': start + 60_000,
                                       'blockStart': start, 'end': start + DAY}]}],
                        'metrics': {'totalWafers': 300, 'completedWafers': sum(predicted),
                                    'minProductRate': min(predicted) / 100,
                                    'meanProductRate': sum(predicted) / 300, 'unscheduledLots': 0,
                                    'completedMonth': 1, 'changeovers': monthly,
                                    'preparationWindowMinutes': 0},
                        'machines': [{'initialRecipe': 'A', 'initialCard': 'C', 'wip': [], 'tasks': [
                            {'start': (start if index <= monthly else end) + index,
                             'recipe': 'AB'[index % 2], 'card': 'C', 'setup': 0,
                             'setupCategory': 'recipe-only' if index else 'unchanged'}
                            for index in range(whole + 1)]}],
                    }

                options = {'evaluationBudget': 14, 'gaDualReference': True, 'gaMonthEndRefinement': True,
                           'gaMonthEndBaselineBudget': 13}
                result = search_schedules(data, options, [0], simulate)
                opt = result['optimization']
                comparison = opt['monthEndComparison']
                selected = reason is None
                self.assertEqual(decodes, [(False, False)] * 13 + [(False, True), (True, selected)])
                self.assertEqual((opt['evaluations'], opt['decodes']), (14, 15))
                self.assertEqual((comparison['referenceTrial'], comparison['candidateTrial']), (2, 14))
                self.assertEqual(comparison['rejection'], reason)
                self.assertEqual(comparison['selected'], selected)
                self.assertEqual(result['metrics']['completedWafers'], sum(row[:3] if selected else reference))
                self.assertEqual(opt['selectedTrial'], 14 if selected else 2)
                if selected:
                    self.assertEqual(opt['selectedPolicyParameters']['monthEndRouteTailMs'], [['L', 0, DAY]])
                default_budget = search_schedules(data, {'evaluationBudget': 14, 'gaDualReference': True},
                                                  [0], simulate)
                reserved_budget = search_schedules(
                    data, {'evaluationBudget': 14, 'gaDualReference': True, 'gaMonthEndRefinement': True},
                    [0], simulate)
                self.assertEqual(default_budget['trials'], reserved_budget['trials'])
                self.assertEqual(default_budget['metrics'], reserved_budget['metrics'])
                self.assertEqual(reserved_budget['optimization']['monthEndBudget'], {
                    'skipReason': 'no-guided-product-incumbent', 'referenceEvaluations': 14,
                    'reservedCandidates': 0})

    def test_late_lot_selection_uses_the_remaining_shortfall(self):
        reference = {'monthEnd': 30 * DAY, 'lots': [
            {'key': str(wafers), 'prod': 'P', 'wafer': wafers, 'complete': 31 * DAY}
            for wafers in (25, 20, 10)]}
        credits = _late_lot_credits(reference, {'P': 35})
        self.assertEqual(list(credits), ['25', '10'])
        self.assertEqual(sum(int(key) for key in credits), 35)

    def test_polish_targets_complete_lots_at_the_48_hour_boundary(self):
        end = 30 * DAY
        ref = {'monthEnd': end, 'lots': [
            {'key': key, 'complete': complete, 'routeTasks': [
                {'opIndex': 0, 'start': end - DAY, 'blockStart': end - 2 * DAY}]}
            for key, complete in (('early', end - 1), ('close', end), ('edge', end + 2 * DAY),
                                  ('late', end + 2 * DAY + 1), ('unplanned', None))]}
        parent = {'monthEndRouteTailMs': {('early', 0): DAY}, 'monthEndLotCredits': {}}
        candidate, targets = _month_end_polish(ref, parent)
        self.assertEqual([lot['key'] for lot in targets], ['close', 'edge'])
        self.assertEqual(candidate['monthEndLotCredits'], {'close': 0.15, 'edge': 0.15})
        self.assertEqual(candidate['monthEndRouteTailMs'], {
            ('early', 0): DAY, ('close', 0): 2 * DAY, ('edge', 0): 4 * DAY})
        self.assertEqual(parent['monthEndLotCredits'], {})

    def test_month_end_cross_policy_protects_both_charged_references(self):
        data = congested_case()
        data['lots'][1][4] = '2026-09-02'
        start = parse_date(data['meta']['start'])
        end = start + 4 * DAY
        for q, accepted in ((75, True), (65, False)):
            with self.subTest(candidate_q=q):
                def simulate(_data, options, policy):
                    bias = policy.get('productBias', {}).get('Q', 0) if policy else 0
                    monthly, whole = 3, 4
                    predicted = (100, 40, 50) if policy else (75, 35, 40)
                    if policy and 'monthEndLotCredits' in policy:
                        self.assertEqual(policy['monthEndLotCredits'], {'Q-1': 0.10})
                        self.assertEqual(policy['lateRecipeAffinityFrom'], end - 2 * DAY)
                        self.assertEqual(policy['closingRecipeAffinityFrom'], end - DAY)
                        self.assertEqual(policy['closingRecipeAffinity'], 0.65)
                        self.assertEqual(policy['postMonthRecipeAffinity'], 0.90)
                        predicted, monthly, whole = (100, q, 50), 1, 3
                    elif bias == -0.50:
                        predicted = (95, 75, 50)
                    elif policy and policy.get('lotBias'):
                        predicted, monthly, whole = (100, 55, 50), 2, 3
                    elif bias == -0.25:
                        predicted = (100, 50, 50)
                    return {
                        'start': start, 'monthEnd': end,
                        'productStats': [{'ppn': ppn, 'predicted': n, 'mps': 100, 'rate': n / 100}
                                         for ppn, n in zip('PQR', predicted)],
                        'lots': [{'key': 'P-1', 'prod': 'P', 'wafer': 25, 'complete': start + DAY,
                                  'release': '2026-09-01', 'routeTasks': [
                                      {'opIndex': 0, 'step': 'CP1', 'start': start,
                                       'blockStart': start, 'end': start + DAY}]},
                                 {'key': 'Q-1', 'prod': 'Q', 'wafer': 25, 'complete': end + 4 * DAY,
                                  'release': '2026-09-02', 'routeTasks': [
                                      {'opIndex': 0, 'step': 'CP1', 'start': end + DAY,
                                       'blockStart': end + DAY, 'end': end + 4 * DAY}]}],
                        'metrics': {'totalWafers': 300, 'completedWafers': sum(predicted),
                                    'minProductRate': min(predicted) / 100,
                                    'meanProductRate': sum(predicted) / 300, 'unscheduledLots': 0,
                                    'completedMonth': 1, 'changeovers': monthly,
                                    'preparationWindowMinutes': 0},
                        'machines': [{'initialRecipe': 'A', 'initialCard': 'C', 'wip': [], 'tasks': [
                            {'start': (start if index <= monthly else end) + index,
                             'recipe': 'AB'[index % 2], 'card': 'C', 'setup': 0,
                             'setupCategory': 'recipe-only' if index else 'unchanged'}
                            for index in range(whole + 1)]}],
                    }
                opts = {'evaluationBudget': 15, 'gaDualReference': True, 'gaMonthEndRefinement': True,
                        'gaMonthEndCrossPolicy': True}
                result = search_schedules(data, opts, [0], simulate)
                opt = result['optimization']
                self.assertEqual((opt['evaluations'], opt['decodes']), (15, 16))
                self.assertEqual([trial['phase'] for trial in result['trials'][-2:]],
                                 ['ga-month-end-reference', 'ga-month-end-cross-policy'])
                compare = opt['monthEndComparison']
                self.assertTrue(compare['referenceTrial'] < 14)
                self.assertIsNone(compare['rejection'])
                self.assertEqual(compare['additionalReference']['referenceTrial'], 14)
                self.assertEqual(compare['additionalReference']['decreasedProducts'], int(not accepted))
                self.assertEqual(compare['selected'], accepted)
                self.assertEqual(opt['selectedTrial'], 15 if accepted else compare['referenceTrial'])

    def test_options_are_bounded_and_explicit_window_is_respected(self):
        result = run(congested_case(), {'algorithm': 'search', 'bakeWindowHours': 4, 'searchIterations': 2})
        self.assertEqual({t['bakeWindowHours'] for t in result['trials']}, {4})
        self.assertLessEqual(result['optimization']['evaluations'], 6)
        for options in ({'algorithm': 'invalid'}, {'searchIterations': -1}, {'gaRefinement': 1},
                        {'gaDeliveryProtection': 1}, {'gaDualReference': 1}, {'gaDualReference': True},
                        {'gaMonthEndRefinement': 1}, {'gaMonthEndRefinement': True},
                        {'gaMonthEndCrossPolicy': 1}, {'gaMonthEndCrossPolicy': True, 'evaluationBudget': 15},
                        {'gaMonthEndRefinement': True, 'evaluationBudget': 13, 'gaRefinement': False},
                        {'searchIterations': True}, {'searchIterations': 33},
                        {'bakeWindowHours': float('nan')}, {'bakeWindowHours': -1},
                        {'bakeWindowHours': list(range(9))}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                run(fixture(), options)


if __name__ == '__main__':
    unittest.main()
