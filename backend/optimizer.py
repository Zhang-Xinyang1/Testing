"""Deterministic multi-start search over complete, feasible simulations.

The simulator is the schedule decoder. Product-priority moves and lot insertion
moves change its decisions; every neighbor is decoded and scored end to end.
No move edits task timestamps or bypasses resource/route constraints.
"""
import copy
import math

from genetic import evolve, schedule_feedback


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
    recipe_optimization = options.get('recipeOptimization', True)
    if type(recipe_optimization) is not bool:
        raise ValueError('recipeOptimization 必须为布尔值')
    options = dict(options, algorithm=algorithm, searchIterations=iterations,
                   recipeOptimization=recipe_optimization)
    best, best_policy, best_window, best_score = None, None, windows[0], None
    trials, seen = [], set()

    def evaluate(window, policy, phase, move='', generation=None):
        nonlocal best, best_policy, best_window, best_score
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
        accepted = best_score is None or score > best_score
        trials.append(dict(summary(result), phase=phase,
                           policy=policy['name'] if policy else 'legacy', move=move,
                           bakeWindowHours=window, accepted=accepted, generation=generation))
        if accepted:
            best, best_policy, best_window, best_score = result, policy, window, score
        return score, schedule_feedback(result) if algorithm == 'ga' and policy is not None else None

    # The original scheduler is always included as an incumbent. Thus search
    # cannot worsen the objective for the same input and BAKE windows.
    for window in (windows[:1] if algorithm == 'ga' else windows):
        evaluate(window, None, 'baseline')
    baseline = summary(best)
    convergence = []
    if algorithm == 'ga':
        convergence = evolve(data, windows, seed, population, budget - len(trials), evaluate, refine=refine)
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
        'algorithm': algorithm, 'version': 5,
        'gaRefinement': refine if algorithm == 'ga' else None,
        'objective': 'leximin-attainment, wafers, scheduled-lots, changeovers, preparation-time, makespan',
        'evaluations': len(trials), 'decodes': len(trials) + 1, 'evaluationBudget': budget,
        'localSearchBudget': iterations if algorithm == 'search' else None,
        'seed': seed if algorithm == 'ga' else None, 'populationSize': population if algorithm == 'ga' else None,
        'convergence': convergence, 'selectedPolicy': best_policy['name'] if best_policy else 'legacy',
        'selectedPolicyParameters': parameters,
        'baseline': baseline, 'selected': summary(best),
        'globalOptimalityProven': False,
    }
    return best
