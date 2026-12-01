"""Deterministic multi-start search over complete, feasible simulations.

The simulator is the schedule decoder. Product-priority moves and lot insertion
moves change its decisions; every neighbor is decoded and scored end to end.
No move edits task timestamps or bypasses resource/route constraints.
"""
import copy
import math

from changeovers import machine_changeovers
from genetic import evolve, schedule_feedback
from input_rules import parse_datetime


POLICIES = (
    {'name': 'balanced', 'workWeight': 0.20, 'tailWeight': 0.5},
    {'name': 'long-route', 'workWeight': 0.40, 'tailWeight': 1.0},
    {'name': 'short-tail', 'workWeight': 0.0, 'tailWeight': -0.25},
)


RECIPE_POLICIES = (
    dict(POLICIES[0], name='recipe-balanced', recipeAffinity=0.20),
    dict(POLICIES[0], name='recipe-feed', recipeAffinity=0.15, stageWeight=-0.20),
    dict(POLICIES[0], name='recipe-campaign', recipeAffinity=0.40, stageWeight=-0.20),
    dict(POLICIES[0], name='recipe-continuity', recipeAffinity=1),
    dict(POLICIES[0], name='recipe-homes', recipeAffinity=2),
)


def objective(result):
    """Compare attainment, output, unscheduled lots, changeovers, preparation and span."""
    rates = tuple(sorted(round(min(1, p['rate']), 12)
                         for p in result['productStats'] if p['mps'] > 0))
    completed = [lot['complete'] for lot in result['lots']
                 if lot.get('complete') is not None and math.isfinite(lot['complete'])]
    span = max(completed + [result['start']]) - result['start']
    return (rates, result['metrics']['completedWafers'],
            -result['metrics']['unscheduledLots'], -result['metrics']['changeovers'],
            -result['metrics']['preparationWindowMinutes'], -span)


def summary(result):
    score = objective(result)
    return {
        'minProductRate': result['metrics']['minProductRate'],
        'meanProductRate': result['metrics']['meanProductRate'],
        'completedMonth': result['metrics']['completedMonth'],
        'completedWafers': result['metrics']['completedWafers'],
        'unscheduledLots': result['metrics']['unscheduledLots'],
        'changeovers': -score[3],
        'makespanHours': -score[5] / 3600000,
        'setupMinutes': -score[4],
    }


def _neighbors(result, policy, recipe_optimization):
    """Raise weak products, or insert a near-late lot earlier in dispatch order."""
    base = policy or POLICIES[0]
    weak = sorted((p for p in result['productStats'] if p['mps'] > 0 and p['rate'] < 1),
                  key=lambda p: (p['rate'], p['ppn']))
    if not weak and recipe_optimization and result['metrics']['changeovers']:
        affinity = base.get('recipeAffinity', 0)
        for amount in (-0.1, 0.1):
            weight = round(affinity + amount, 2)
            if 0 < weight < 1:
                yield 'affinity:%s' % weight, dict(base, recipeAffinity=weight)
    # Interleave neighborhoods so a small budget still tries both types.
    for product in weak[:4]:
        for amount in (0.25, 0.5):
            candidate = copy.deepcopy(base)
            bias = candidate.setdefault('productBias', {})
            bias[product['ppn']] = bias.get(product['ppn'], 0) - amount
            yield 'product:' + product['ppn'], candidate
        late = sorted((lot for lot in result['lots']
                       if lot['prod'] == product['ppn']
                       and lot['complete'] > result['monthEnd']
                       and math.isfinite(lot['complete'])),
                      key=lambda lot: (lot['complete'], lot['key']))
        for lot in late[:2]:
            candidate = copy.deepcopy(base)
            bias = candidate.setdefault('lotBias', {})
            bias[lot['key']] = bias.get(lot['key'], 0) - 0.75
            yield 'insert:' + lot['key'], candidate


def _whole_schedule_changeovers(result):
    def parse_ms(value):
        return parse_datetime(value).timestamp() * 1000

    total = 0
    for machine in result['machines']:
        counted = dict(machine)
        machine_changeovers(counted, result['start'], math.inf, parse_ms, False)
        total += counted['changeoverCount']
    return total


def _compare_delivery(reference, candidate, reference_trial, phase):
    predicted = {product['ppn']: product['predicted'] for product in reference['productStats']}
    rows = [{'ppn': p['ppn'], 'referenceWafers': predicted[p['ppn']],
             'candidateWafers': p['predicted'], 'deltaWafers': p['predicted'] - predicted[p['ppn']]}
            for p in candidate['productStats']]
    return {
        'referenceTrial': reference_trial, 'phase': phase,
        'referenceWafers': reference['metrics']['completedWafers'],
        'candidateWafers': candidate['metrics']['completedWafers'],
        'referenceUnscheduledLots': reference['metrics']['unscheduledLots'],
        'candidateUnscheduledLots': candidate['metrics']['unscheduledLots'],
        'referenceChangeovers': reference['metrics']['changeovers'],
        'candidateChangeovers': candidate['metrics']['changeovers'],
        'referenceWholeScheduleChangeovers': _whole_schedule_changeovers(reference),
        'candidateWholeScheduleChangeovers': _whole_schedule_changeovers(candidate),
        'improvedProducts': sum(row['deltaWafers'] > 0 for row in rows),
        'unchangedProducts': sum(row['deltaWafers'] == 0 for row in rows),
        'decreasedProducts': sum(row['deltaWafers'] < 0 for row in rows),
        'products': rows,
    }


def _delivery_rejection(comparison):
    if (comparison['decreasedProducts'] or
            comparison['candidateWafers'] < comparison['referenceWafers']):
        return 'delivery-decreased'
    if comparison['candidateUnscheduledLots'] > comparison['referenceUnscheduledLots']:
        return 'unscheduled-lots-increased'
    if comparison['candidateChangeovers'] >= comparison['referenceChangeovers']:
        return 'no-monthly-changeover-improvement'
    if comparison['candidateWholeScheduleChangeovers'] > comparison['referenceWholeScheduleChangeovers']:
        return 'whole-schedule-changeovers-increased'
    return None


def search_schedules(data, options, windows, simulate):
    algorithm = options.get('algorithm', 'ga')
    if algorithm not in ('greedy', 'search', 'ga'):
        raise ValueError('algorithm 必须为 ga、search 或 greedy')
    budget = options.get('evaluationBudget', 12 if algorithm == 'ga' else 64)
    seed = options.get('seed', 20261201)
    population = options.get('populationSize', 5)
    if type(budget) is not int or not 1 <= budget <= 128:
        raise ValueError('evaluationBudget 必须为 1 至 128 的整数')
    if type(seed) is not int or not 0 <= seed <= 2 ** 32 - 1:
        raise ValueError('seed 必须为 0 至 4294967295 的整数')
    if type(population) is not int or not 2 <= population <= 12:
        raise ValueError('populationSize 必须为 2 至 12 的整数')
    iterations = options.get('searchIterations', 8)
    if type(iterations) is not int or not 0 <= iterations <= 32:
        raise ValueError('searchIterations 必须为 0 至 32 的整数')
    refine = options.get('gaRefinement', True)
    if type(refine) is not bool:
        raise ValueError('gaRefinement 必须为布尔值')
    protect_delivery = options.get('gaDeliveryProtection', True)
    if type(protect_delivery) is not bool:
        raise ValueError('gaDeliveryProtection 必须为布尔值')
    dual_reference = options.get('gaDualReference', False)
    if type(dual_reference) is not bool:
        raise ValueError('gaDualReference 必须为布尔值')
    if algorithm == 'ga' and dual_reference and budget < 13:
        raise ValueError('双参考交付保护须分配至少 13 个候选')
    recipe_optimization = options.get('recipeOptimization', True)
    if type(recipe_optimization) is not bool:
        raise ValueError('recipeOptimization 必须为布尔值')
    options = dict(options, algorithm=algorithm, searchIterations=iterations,
                   recipeOptimization=recipe_optimization)
    best, best_policy, best_window, best_score = None, None, windows[0], None
    trials, seen = [], set()
    best_trial, delivery_comparison = None, None

    def evaluate(window, policy, phase, move='', generation=None, references=()):
        nonlocal best, best_policy, best_window, best_score, best_trial, delivery_comparison
        if len(trials) >= budget:
            return None
        # Identity excludes the human-readable name; equal neighbors are not rerun.
        identity = (window, None if policy is None else (
            policy['workWeight'], policy['tailWeight'], policy.get('recipeAffinity', 0),
            policy.get('stageWeight', 0), policy.get('holdHours', 0), policy.get('matchTolerance'),
            tuple(sorted(policy.get('productBias', {}).items())),
            tuple(sorted(policy.get('lotBias', {}).items())),
            tuple(sorted(policy.get('recipeBias', {}).items())),
            tuple(sorted(policy.get('operationBias', {}).items()))))
        if identity in seen:
            return None
        seen.add(identity)
        result = simulate(data, dict(options, bakeWindowHours=window, explainChanges=False), policy)
        score = objective(result)
        accepted = phase != 'ga-reference' and (best_score is None or score > best_score)
        if references:
            comparisons = [_compare_delivery(reference, result, number, phase)
                           for reference, number in references]
            for comparison in comparisons:
                comparison['rejection'] = _delivery_rejection(comparison)
            accepted = accepted and not any(item['rejection'] for item in comparisons)
            for comparison in comparisons:
                comparison.update(candidateTrial=len(trials) + 1, selected=accepted)
            delivery_comparison = comparisons[0]
            delivery_comparison['selectionRejection'] = 'objective' if (
                not accepted and not any(item['rejection'] for item in comparisons)) else None
            if len(comparisons) > 1:
                delivery_comparison['additionalReference'] = comparisons[1]
        elif protect_delivery and phase == 'ga-refinement' and best is not None:
            comparison = _compare_delivery(best, result, best_trial, phase)
            joint_regression = (comparison['candidateWafers'] < comparison['referenceWafers'] and
                                comparison['candidateChangeovers'] > comparison['referenceChangeovers'])
            accepted = accepted and not joint_regression
            reason = 'joint-regression' if joint_regression else None if accepted else 'objective'
            comparison.update(candidateTrial=len(trials) + 1, selected=accepted, rejection=reason)
            delivery_comparison = comparison
        trials.append(dict(summary(result), phase=phase,
                           policy=policy['name'] if policy else 'legacy', move=move,
                           bakeWindowHours=window, accepted=accepted, generation=generation))
        if accepted:
            best, best_policy, best_window, best_score = result, policy, window, score
            best_trial = len(trials)
        feedback = schedule_feedback(result) if algorithm == 'ga' and policy is not None else None
        return score, feedback, result

    def evaluate_delivery_candidate(generation, remaining, proposed):
        if remaining == 2 and (not dual_reference or proposed is None):
            return 0
        reference, number, policy, window = best, best_trial, best_policy, best_window
        if policy is None or not reference['metrics']['changeovers'] or not reference['metrics']['completedWafers']:
            return 0
        affinity = policy.get('recipeAffinity', 0)
        if not 0 <= affinity < 1 or not any(p['predicted'] < p['mps'] for p in reference['productStats']):
            return 0
        late = [lot for lot in reference['lots']
                if lot['complete'] is not None and math.isfinite(lot['complete'])
                and lot['complete'] >= reference['monthEnd']]
        release_times = {max(reference['start'], parse_datetime(lot['release']).timestamp() * 1000)
                         for lot in reference['lots']}
        if not late or len(release_times) < 2:
            return 0

        references = [(reference, number)]
        started = len(trials)
        shortage = {}
        phase, penalty, boost = 'ga-delivery', 0.20, 0.10
        if remaining == 2:
            move, refinement = proposed
            reference_score = best_score
            evaluated = evaluate(refinement.window, refinement.policy(), 'ga-reference', move, generation)
            if evaluated is None:
                return 0
            score, _, alternative = evaluated
            if score > reference_score:
                references.append((alternative, len(trials)))
                previous = {p['ppn']: p['predicted'] for p in reference['productStats']}
                shortage = {p['ppn']: max(0, p['predicted'] - previous[p['ppn']])
                            for p in alternative['productStats']}
                phase, penalty, boost = 'ga-dual-delivery', 0.30, 0.15
                late.sort(key=lambda lot: (lot['wafer'], lot['complete'], lot['key']))

        bias = dict(policy.get('lotBias', {}))
        for lot in late:
            ppn, key = lot['prod'], lot['key']
            if shortage.get(ppn, 0) > 0:
                shortage[ppn] -= lot['wafer']
            else:
                bias[key] = bias.get(key, 0) + penalty
        candidate = dict(policy, lotBias=bias, recipeAffinity=min(0.99, round(affinity + boost, 2)))
        evaluate(window, candidate, phase, 'protect-on-time-lots', generation, references)
        return len(trials) - started

    # The original scheduler is always included as an incumbent. Thus search
    # cannot worsen the objective for the same input and BAKE windows.
    for window in (windows[:1] if algorithm == 'ga' else windows):
        evaluate(window, None, 'baseline')
    baseline = summary(best)
    convergence = []
    if algorithm == 'ga':
        convergence = evolve(data, windows, seed, population, budget - len(trials), evaluate,
                             refine=refine,
                             delivery_candidate=evaluate_delivery_candidate if protect_delivery else None)
    if algorithm == 'search':
        cp_recipes = {op[1] for route in data.get('flows', {}).values()
                      for op in route if op[0].startswith('CP')}
        policies = POLICIES
        if recipe_optimization and len(cp_recipes) > 1:
            policies += RECIPE_POLICIES
        # Try the first window of every policy before spending a tight budget on
        # additional windows. Reserve up to a third for local moves.
        initial_limit = max(min(len(windows) + len(policies), budget),
                            budget - min(iterations, budget // 3))
        for window in windows:
            for policy in policies:
                if len(trials) >= initial_limit:
                    break
                if window == windows[0] or policy.get('recipeAffinity', 0) < 1:
                    evaluate(window, policy, 'multi-start')
        evaluated = 0
        while evaluated < iterations and len(trials) < budget:
            progressed = False
            # Freeze the parent of this neighborhood even if a move is accepted.
            parent, policy, window = best, best_policy, best_window
            for move, neighbor in _neighbors(parent, policy, recipe_optimization):
                if evaluate(window, neighbor, 'local-search', move):
                    evaluated += 1
                    progressed = True
                if evaluated >= iterations:
                    break
            if not progressed:
                break

    if convergence:
        incumbent = trials[0]
        for generation in convergence:
            for item in trials[:1 + generation['evaluated']]:
                if item['accepted']:
                    incumbent = item
            generation['best'] = {key: incumbent[key] for key in
                                  ('completedWafers', 'minProductRate', 'changeovers', 'setupMinutes')}
    selected = simulate(data, dict(options, bakeWindowHours=best_window, explainChanges=True), best_policy)
    if objective(selected) != best_score:
        raise AssertionError('诊断回放与所选候选评分不一致')
    parameters = copy.deepcopy(best_policy)
    if parameters and 'operationBias' in parameters:
        parameters['operationBias'] = [[*key, weight] for key, weight in parameters['operationBias'].items()]
    best = selected
    best['trials'] = trials
    best['optimization'] = {
        'algorithm': algorithm, 'version': 6,
        'gaDeliveryProtection': protect_delivery if algorithm == 'ga' else None,
        'gaDualReference': dual_reference if algorithm == 'ga' else None,
        'deliveryComparison': delivery_comparison,
        'gaRefinement': refine if algorithm == 'ga' else None,
        'objective': 'leximin-attainment, wafers, scheduled-lots, changeovers, preparation-time, makespan',
        'evaluations': len(trials), 'decodes': len(trials) + 1, 'evaluationBudget': budget,
        'localSearchBudget': iterations if algorithm == 'search' else None,
        'seed': seed if algorithm == 'ga' else None, 'populationSize': population if algorithm == 'ga' else None,
        'convergence': convergence, 'selectedTrial': best_trial,
        'selectedPolicy': best_policy['name'] if best_policy else 'legacy',
        'selectedPolicyParameters': parameters,
        'baseline': baseline, 'selected': summary(best),
        'globalOptimalityProven': False,
    }
    return best
