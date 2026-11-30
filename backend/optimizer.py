"""Deterministic multi-start search over complete, feasible simulations.

The simulator is the schedule decoder. Product-priority moves and lot insertion
moves change its decisions; every neighbor is decoded and scored end to end.
No move edits task timestamps or bypasses resource/route constraints.
"""
import copy
import math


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
    """Lexicographic max-min attainment, output, feasibility, recipe changes, span, physical setups."""
    rates = tuple(sorted(round(min(1, p['rate']), 12)
                         for p in result['productStats'] if p['mps'] > 0))
    completed = [lot['complete'] for lot in result['lots']
                 if lot.get('complete') is not None and math.isfinite(lot['complete'])]
    span = max(completed + [result['start']]) - result['start']
    return (rates, result['metrics']['completedWafers'],
            -result['metrics']['unscheduledLots'], -result['metrics']['recipeChanges'], -span,
            -sum(m['setupMs'] for m in result['machines']))


def summary(result):
    score = objective(result)
    return {
        'minProductRate': result['metrics']['minProductRate'],
        'meanProductRate': result['metrics']['meanProductRate'],
        'completedMonth': result['metrics']['completedMonth'],
        'completedWafers': result['metrics']['completedWafers'],
        'unscheduledLots': result['metrics']['unscheduledLots'],
        'recipeChanges': -score[3],
        'makespanHours': -score[4] / 3600000,
        'setupMinutes': -score[5] / 60000,
    }


def _neighbors(result, policy, recipe_optimization):
    """Raise weak products, or insert a near-late lot earlier in dispatch order."""
    base = policy or POLICIES[0]
    weak = sorted((p for p in result['productStats'] if p['mps'] > 0 and p['rate'] < 1),
                  key=lambda p: (p['rate'], p['ppn']))
    if not weak and recipe_optimization and result['metrics']['recipeChanges']:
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
    algorithm = options.get('algorithm', 'search')
    if algorithm not in ('greedy', 'search'):
        raise ValueError('algorithm 必须为 greedy 或 search')
    iterations = options.get('searchIterations', 8)
    if type(iterations) is not int or not 0 <= iterations <= 32:
        raise ValueError('searchIterations 必须为 0 至 32 的整数')
    recipe_optimization = options.get('recipeOptimization', True)
    if type(recipe_optimization) is not bool:
        raise ValueError('recipeOptimization 必须为布尔值')
    options = dict(options, algorithm=algorithm, searchIterations=iterations,
                   recipeOptimization=recipe_optimization)
    best, best_policy, best_window = None, None, windows[0]
    trials, seen = [], set()

    def evaluate(window, policy, phase, move=''):
        nonlocal best, best_policy, best_window
        # Identity excludes the human-readable name; equal neighbors are not rerun.
        identity = (window, None if policy is None else (
            policy['workWeight'], policy['tailWeight'], policy.get('recipeAffinity', 0),
            policy.get('stageWeight', 0),
            tuple(sorted(policy.get('productBias', {}).items())),
            tuple(sorted(policy.get('lotBias', {}).items()))))
        if identity in seen:
            return False
        seen.add(identity)
        result = simulate(data, dict(options, bakeWindowHours=window), policy)
        accepted = best is None or objective(result) > objective(best)
        trials.append(dict(summary(result), phase=phase,
                           policy=policy['name'] if policy else 'legacy', move=move,
                           bakeWindowHours=window, accepted=accepted))
        if accepted:
            best, best_policy, best_window = result, policy, window
        return True

    # The original scheduler is always included as an incumbent. Thus search
    # cannot worsen the objective for the same input and BAKE windows.
    for window in windows:
        evaluate(window, None, 'baseline')
    baseline = summary(best)
    if algorithm == 'search':
        cp_recipes = {op[1] for route in data.get('flows', {}).values()
                      for op in route if op[0].startswith('CP')}
        for policy in POLICIES:
            for window in windows:
                evaluate(window, policy, 'multi-start')
        if recipe_optimization and len(cp_recipes) > 1:
            for policy in RECIPE_POLICIES:
                for window in windows[:1] if policy['recipeAffinity'] >= 1 else windows:
                    evaluate(window, policy, 'multi-start')
        evaluated = 0
        while evaluated < iterations:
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

    best['trials'] = trials
    best['optimization'] = {
        'algorithm': algorithm, 'version': 2,
        'objective': 'leximin-attainment, wafers, scheduled-lots, recipe-changes, makespan, setup-time',
        'evaluations': len(trials), 'localSearchBudget': iterations,
        'selectedPolicy': best_policy['name'] if best_policy else 'legacy',
        'selectedPolicyParameters': copy.deepcopy(best_policy),
        'baseline': baseline, 'selected': summary(best),
        'globalOptimalityProven': False,
    }
    return best
