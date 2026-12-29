"""Deterministic multi-start search over complete, feasible simulations.

The simulator is the schedule decoder. Product-priority moves and lot insertion
moves change its decisions; every neighbor is decoded and scored end to end.
No move edits task timestamps or bypasses resource/route constraints.
"""
import copy
import math
import time
from collections import Counter, defaultdict

from changeovers import machine_changeovers
from genetic import evolve, schedule_feedback
from input_rules import parse_datetime
from schedule_ranking import OVERALL_MPS, PRODUCT_LEXIMIN, overall_mode, rank


DAY_MS = 24 * 60 * 60 * 1000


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


def overall_objective(result):
    ends = _schedule_ends(result)
    return rank(result['metrics']['completedWafers'], result['metrics']['changeovers'],
                _whole_schedule_changeovers(result), ends['lastLotEnd'],
                max(ends['lastLotEnd'], ends['lastResourceEnd']))


def overall_summary(result):
    return dict(summary(result), totalMps=result['metrics']['totalWafers'],
                wholeScheduleChangeovers=_whole_schedule_changeovers(result))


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
        machine_changeovers(counted, result['start'], math.inf, parse_ms, False,
                            count_initial=bool(result.get('rollingPlan')))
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


def _has_staggered_releases(start, releases):
    first = None
    for release in releases:
        instant = max(start, parse_datetime(release).timestamp() * 1000)
        if first is None:
            first = instant
        elif instant != first:
            return True
    return False


def _delivery_shortfalls(reference, alternative):
    predicted = {p['ppn']: p['predicted'] for p in reference['productStats']}
    return {p['ppn']: p['predicted'] - predicted[p['ppn']]
            for p in alternative['productStats'] if p['predicted'] > predicted[p['ppn']]}


def _late_lot_credits(reference, shortfalls):
    candidates = {}
    cutoff = reference['monthEnd']
    for lot in reference['lots']:
        complete = lot['complete']
        if lot['prod'] in shortfalls and complete is not None and math.isfinite(complete) and complete >= cutoff:
            candidates.setdefault(lot['prod'], []).append(lot)
    credits = {}
    for ppn, quantity in shortfalls.items():
        lots = candidates.get(ppn, [])
        while quantity > 0 and lots:
            index = min(range(len(lots)), key=lambda i: (
                max(quantity - lots[i]['wafer'], 0), abs(quantity - lots[i]['wafer']),
                lots[i]['complete'], lots[i]['key']))
            lot = lots.pop(index)
            late_days = (lot['complete'] - cutoff) / DAY_MS
            credits[lot['key']] = 0.10 * min(2, late_days / 4)
            quantity -= lot['wafer']
    return credits


def _month_end_policy(reference, parent, alternative=None):
    month_end = reference['monthEnd']
    affinity = parent.get('recipeAffinity', 0)
    if alternative is None:
        qualifying = (lot for lot in reference['lots']
                      if lot['complete'] is not None and lot['complete'] <= month_end + 3 * DAY_MS)
        profile = {'lateRecipeAffinity': min(0.99, round(affinity + 0.10, 2))}
        days, fraction = 7, 4
    else:
        credits = _late_lot_credits(reference, _delivery_shortfalls(reference, alternative))
        qualifying = (lot for lot in reference['lots']
                      if lot['complete'] is not None and (lot['complete'] < month_end or lot['key'] in credits))
        closing_start = month_end - min((month_end - reference['start']) / 4, 3 * DAY_MS)
        profile = {'lateRecipeAffinity': affinity, 'postMonthRecipeAffinity': max(affinity, 0.90),
                   'closingRecipeAffinity': max(affinity, 0.65), 'closingRecipeAffinityFrom': closing_start,
                   'monthEndLotCredits': credits}
        days, fraction = 14, 2
    tails = {(lot['key'], task['opIndex']): lot['complete'] - task.get('blockStart', task['start'])
             for lot in qualifying for task in lot['routeTasks']}
    if not tails:
        return None
    start = month_end - min((month_end - reference['start']) / fraction, days * DAY_MS)
    return dict(parent, **profile, monthEndRouteTailMs=tails, lateRecipeAffinityFrom=start)


def _month_end_polish(reference, parent):
    cutoff = reference['monthEnd']
    nearby = [lot for lot in reference['lots']
              if lot['complete'] is not None and cutoff <= lot['complete'] <= cutoff + 2 * DAY_MS]
    if not nearby:
        return None, []
    tails = dict(parent['monthEndRouteTailMs'])
    credits = dict(parent['monthEndLotCredits'])
    for lot in nearby:
        credits[lot['key']] = 0.15
        for task in lot['routeTasks']:
            tails[lot['key'], task['opIndex']] = lot['complete'] - task.get('blockStart', task['start'])
    candidate = dict(parent, monthEndRouteTailMs=tails, monthEndLotCredits=credits)
    return candidate, nearby


def _delivery_rejection(comparison):
    if (comparison['decreasedProducts'] or
            comparison['candidateWafers'] < comparison['referenceWafers']):
        return 'delivery-decreased'
    if comparison['candidateUnscheduledLots'] > comparison['referenceUnscheduledLots']:
        return 'unscheduled-lots-increased'
    gain = (comparison['phase'] in ('ga-month-end', 'ga-month-end-cross-policy', 'ga-month-end-polish') and
            comparison['candidateWafers'] > comparison['referenceWafers'])
    if (comparison['candidateChangeovers'] > comparison['referenceChangeovers'] or
            (comparison['candidateChangeovers'] == comparison['referenceChangeovers'] and not gain)):
        return 'no-monthly-changeover-improvement'
    if comparison['candidateWholeScheduleChangeovers'] > comparison['referenceWholeScheduleChangeovers']:
        return 'whole-schedule-changeovers-increased'
    return None


def _cp_start_targets(reference):
    cutoff = reference['monthEnd']
    short = {row['ppn'] for row in reference['productStats'] if row['predicted'] < row['mps']}
    queued = Counter()
    late = defaultdict(list)
    for lot in reference['lots']:
        complete = lot['complete']
        if lot['prod'] not in short or complete is None or not math.isfinite(complete) or complete < cutoff:
            continue
        first = next((task for task in lot['routeTasks'] if task.get('kind') == 'cp'), None)
        if not first or first['step'] != 'CP1':
            continue
        machine_type = first['type']
        late[machine_type].append((lot, first))
        if first['blockStart'] >= cutoff:
            queued[machine_type] += lot['wafer']
    if not queued:
        return None, 0, []
    machine_type = min(queued, key=lambda key: (-queued[key], key))
    # Use the queue to find the constrained type, then rank its late lots by route work.
    targets = sorted(late[machine_type], key=lambda pair: (
        sum(task['end'] - task['start'] for task in pair[0]['routeTasks']), pair[0]['complete']))[:4]
    return machine_type, queued[machine_type], targets


def _schedule_ends(result):
    last_lot = max([result['start']] + [lot['complete'] for lot in result['lots']
                                       if lot['complete'] is not None and math.isfinite(lot['complete'])])
    last_resource = max([result['start']] + [task['end'] for task in result['cpTasks']]
                        + [batch['end'] for batch in result['batches']])
    return {'lastLotEnd': last_lot, 'lastResourceEnd': last_resource, 'horizonEnd': result['horizonEnd']}


def _cp_start_rejection(comparison):
    if comparison['decreasedProducts'] or comparison['candidateWafers'] < comparison['referenceWafers']:
        return 'delivery-decreased'
    if comparison['candidateUnscheduledLots'] > comparison['referenceUnscheduledLots']:
        return 'unscheduled-lots-increased'
    if comparison['candidateChangeovers'] > comparison['referenceChangeovers']:
        return 'monthly-changeovers-increased'
    if comparison['candidateWholeScheduleChangeovers'] > comparison['referenceWholeScheduleChangeovers']:
        return 'whole-schedule-changeovers-increased'
    if any(value > comparison['referenceEnds'][key] for key, value in comparison['candidateEnds'].items()):
        return 'schedule-ended-later'
    if (comparison['candidateWafers'] == comparison['referenceWafers'] and
            comparison['candidateChangeovers'] == comparison['referenceChangeovers'] and
            comparison['candidateWholeScheduleChangeovers'] == comparison['referenceWholeScheduleChangeovers']):
        return 'no-improvement'
    return None


def _try_cp_start_refinement(data, options, reference, parent, reference_trial, simulate, review=None):
    report = {'extraDecodes': 0, 'runtimeMs': 0, 'selected': False}
    if reference['wip']:
        return reference, dict(report, skipReason='wip'), parent
    if not _has_staggered_releases(reference['start'], (lot['release'] for lot in reference['lots'])):
        return reference, dict(report, skipReason='single-release'), parent
    if parent is None:
        return reference, dict(report, skipReason='no-dispatch-policy'), parent
    machine_type, queued_wafers, targets = _cp_start_targets(reference)
    if not targets:
        return reference, dict(report, skipReason='no-cp1-backlog'), parent

    started = time.perf_counter()
    bias = dict(parent.get('operationBias', {}))
    adjustments = []
    for lot, task in targets:
        key = lot['key'], task['opIndex']
        reference_bias = bias.get(key)
        bias[key] = (reference_bias or 0) - 0.25
        adjustments.append({'lotKey': lot['key'], 'lotId': lot['id'], 'ppn': lot['prod'], 'step': task['step'],
                            'opIndex': task['opIndex'], 'referenceOperationBias': reference_bias, 'operationBias': bias[key]})
    candidate_policy = dict(parent, operationBias=bias)
    alternate = simulate(data, options, candidate_policy)
    if review is not None:
        review(alternate, candidate_policy, reference_trial)
    comparison = _compare_delivery(reference, alternate, reference_trial, 'cp-start-refinement')
    comparison.update(referenceEnds=_schedule_ends(reference), candidateEnds=_schedule_ends(alternate))
    rejected = _cp_start_rejection(comparison)
    violations = None
    if rejected is None:
        from diagnostics import inspect_run

        findings, _ = inspect_run({'input': data, 'result': alternate})
        violations = [finding for finding in findings if finding['code'].startswith('R')]
        if violations:
            rejected = 'hard-constraint-violation'
    report.update(extraDecodes=1, runtimeMs=round((time.perf_counter() - started) * 1000, 2),
                  selected=rejected is None, rejection=rejected, machineType=machine_type,
                  waitingWafersAtCutoff=queued_wafers, targetOperations=adjustments, comparison=comparison,
                  hardViolations=violations, cpReassignment=alternate.pop('cpReassignment', None),
                  cpBlockReassignment=alternate.pop('cpBlockReassignment', None))
    return (alternate, report, candidate_policy) if rejected is None else (reference, report, parent)


def search_schedules(data, options, windows, simulate):
    aggregate = overall_mode(options)
    overall_draft = None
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
    month_end_refinement = options.get('gaMonthEndRefinement', False)
    if type(month_end_refinement) is not bool:
        raise ValueError('gaMonthEndRefinement 必须为布尔值')
    if algorithm == 'ga' and month_end_refinement and budget < (14 if dual_reference else 13):
        raise ValueError('GA 月末交付试排须分配至少 13 个候选，双参考模式至少 14 个')
    cp_reassignment = options.get('gaCpReassignment', month_end_refinement)
    if type(cp_reassignment) is not bool:
        raise ValueError('gaCpReassignment 必须为布尔值')
    cp_blocks = options.get('gaCpBlocks', True)
    if type(cp_blocks) is not bool:
        raise ValueError('gaCpBlocks 必须为布尔值')
    cross_policy = options.get('gaMonthEndCrossPolicy', False)
    if type(cross_policy) is not bool:
        raise ValueError('gaMonthEndCrossPolicy 必须为布尔值')
    if algorithm == 'ga' and cross_policy and (not dual_reference or not month_end_refinement or budget < 15):
        raise ValueError('GA 月末双策略须开启双参考与月末交付试排，并分配至少 15 个候选')
    if algorithm == 'ga' and month_end_refinement and (not refine or not protect_delivery):
        raise ValueError('GA 月末交付试排须开启 GA 微调与交付保护')
    polish = options.get('gaMonthEndPolish', False)
    if type(polish) is not bool:
        raise ValueError('gaMonthEndPolish 必须为布尔值')
    if algorithm == 'ga' and polish and (not cross_policy or budget < 16):
        raise ValueError('GA 双策略后试排须开启月末双策略，并分配至少 16 个候选')
    cp_start_refinement = options.get('gaCpStartRefinement', polish and cp_blocks)
    if type(cp_start_refinement) is not bool:
        raise ValueError('gaCpStartRefinement 必须为布尔值')
    cp_exchange = options.get('gaCpCrossPlatformExchange', False)
    cp_exchange_budget = options.get('gaCpCrossPlatformBudget', 1600)
    if type(cp_exchange) is not bool:
        raise ValueError('gaCpCrossPlatformExchange 必须为布尔值')
    if type(cp_exchange_budget) is not int or not 1 <= cp_exchange_budget <= 6000:
        raise ValueError('跨机型工序图预算须为 1 至 6000 的整数')
    cp_iterative = options.get('gaCpIterativeRefinement', False)
    cp1_deadline = options.get('gaCp1DeadlineRefinement', False)
    if type(cp_iterative) is not bool or type(cp1_deadline) is not bool:
        raise ValueError('gaCpIterativeRefinement 与 gaCp1DeadlineRefinement 须为布尔值')
    lot_delivery_repair = options.get('gaLotDeliveryRepair', False)
    if type(lot_delivery_repair) is not bool:
        raise ValueError('gaLotDeliveryRepair 须为布尔值')
    lot_suffix_card = options.get('gaLotSuffixCardRepair', False)
    if type(lot_suffix_card) is not bool or (algorithm == 'ga' and lot_suffix_card and not lot_delivery_repair):
        raise ValueError('gaLotSuffixCardRepair 须为布尔值，并在 GA 中与交付修复一同启用')
    lot_final_cp = options.get('gaLotFinalCpRepair', False)
    if type(lot_final_cp) is not bool or (algorithm == 'ga' and lot_final_cp and not lot_delivery_repair):
        raise ValueError('gaLotFinalCpRepair 须为布尔值，并在 GA 中与交付修复一同启用')
    lot_same_state_backfill = options.get('gaLotSameStateBackfill', False)
    if type(lot_same_state_backfill) is not bool or (algorithm == 'ga' and lot_same_state_backfill and not lot_final_cp):
        raise ValueError('gaLotSameStateBackfill 须为布尔值，并在 GA 中与末炉后修复一同启用')
    critical_finish_card = options.get('gaCriticalFinishCardReuse', False)
    if type(critical_finish_card) is not bool or (algorithm == 'ga' and critical_finish_card and not lot_final_cp):
        raise ValueError('gaCriticalFinishCardReuse 须为布尔值，并在 GA 中与末炉后修复一同启用')
    same_product_swap = options.get('gaSameProductFinalCpSwap', False)
    if type(same_product_swap) is not bool or (algorithm == 'ga' and same_product_swap and not lot_final_cp):
        raise ValueError('gaSameProductFinalCpSwap 须为布尔值，并在 GA 中与末炉后修复一同启用')
    baseline_budget = options.get('gaMonthEndBaselineBudget')
    cross_policy_slots = 2 if cross_policy else 1
    month_end_slots = cross_policy_slots + int(polish)
    if baseline_budget is not None and (
            type(baseline_budget) is not int or not month_end_refinement
            or not (13 if dual_reference else 12) <= baseline_budget <= budget - month_end_slots):
        raise ValueError('月末参考 GA 候选数须满足原 GA 最低预算，并为月末试排保留候选名额')
    recipe_optimization = options.get('recipeOptimization', True)
    if type(recipe_optimization) is not bool:
        raise ValueError('recipeOptimization 必须为布尔值')
    options = dict(options, algorithm=algorithm, searchIterations=iterations,
                   recipeOptimization=recipe_optimization, _reassignCpAfterDecode=False,
                   _reassignCpBlocksAfterDecode=False, _captureDecodedContext=False)
    if aggregate:
        # Preserve the proven candidate stream as one nomination heuristic. Its
        # intermediate incumbent only shapes future policies, never the final rank.
        options['optimizationObjective'] = PRODUCT_LEXIMIN
    best, best_policy, best_window, best_score = None, None, windows[0], None
    trials, seen = [], set()
    best_trial, delivery_comparison, month_end_comparison, polish_comparison = None, None, None, None
    delivery_parent = None
    reserve_month_end = (algorithm == 'ga' and month_end_refinement
                         and _has_staggered_releases(
                             parse_datetime(data['meta']['start']).timestamp() * 1000,
                             (lot[4] for lot in (data.get('lots') or []))))
    polish_skip = None
    if polish:
        if not reserve_month_end:
            polish_skip = 'single-release'
        elif not cp_reassignment:
            polish_skip = 'graph-disabled'
        elif data.get('wip'):
            polish_skip = 'wip'
    polish_reserved = polish and polish_skip is None
    month_end_budget = None
    if algorithm == 'ga' and month_end_refinement:
        month_end_budget = {'skipReason': None if reserve_month_end else 'single-release'}
        if polish:
            month_end_budget['polishSkipReason'] = polish_skip

    def evaluate(window, policy, phase, move='', generation=None, references=()):
        nonlocal best, best_policy, best_window, best_score, best_trial
        nonlocal delivery_comparison, month_end_comparison, polish_comparison
        nonlocal overall_draft
        if len(trials) >= budget:
            return None
        # Identity excludes the human-readable name; equal neighbors are not rerun.
        identity = (window, None if policy is None else (
            policy['workWeight'], policy['tailWeight'], policy.get('recipeAffinity', 0),
            policy.get('stageWeight', 0), policy.get('holdHours', 0), policy.get('matchTolerance'),
            policy.get('lateRecipeAffinity'), policy.get('lateRecipeAffinityFrom'),
            policy.get('postMonthRecipeAffinity'),
            policy.get('closingRecipeAffinity'), policy.get('closingRecipeAffinityFrom'),
            tuple(sorted(policy.get('monthEndLotCredits', {}).items())),
            tuple(sorted(policy.get('monthEndRouteTailMs', {}).items())),
            tuple(sorted(policy.get('productBias', {}).items())),
            tuple(sorted(policy.get('lotBias', {}).items())),
            tuple(sorted(policy.get('recipeBias', {}).items())),
            tuple(sorted(policy.get('operationBias', {}).items()))))
        if identity in seen:
            return None
        seen.add(identity)
        graph_before_selection = cp_reassignment and phase == 'ga-month-end-polish'
        result = simulate(data, dict(options, bakeWindowHours=window, explainChanges=aggregate,
                                     _captureDecodedContext=aggregate,
                                     _reassignCpAfterDecode=graph_before_selection), policy)
        decoded = result.pop('_decodedContext', None) if aggregate else None
        score = objective(result)
        accepted = phase not in ('ga-reference', 'ga-month-end-reference') and (best_score is None or score > best_score)
        if references:
            comparisons = [_compare_delivery(reference, result, number, phase)
                           for reference, number in references]
            for comparison in comparisons:
                comparison['rejection'] = _delivery_rejection(comparison)
            accepted = accepted and not any(item['rejection'] for item in comparisons)
            for comparison in comparisons:
                comparison.update(candidateTrial=len(trials) + 1, selected=accepted)
            comparison = comparisons[0]
            comparison['selectionRejection'] = 'objective' if (
                not accepted and not any(item['rejection'] for item in comparisons)) else None
            if len(comparisons) > 1:
                comparison['additionalReference'] = comparisons[1]
            if phase in ('ga-month-end', 'ga-month-end-cross-policy'):
                comparison['recipeAffinityFrom'] = policy['lateRecipeAffinityFrom']
                comparison['referenceRecipeAffinity'] = best_policy.get('recipeAffinity', 0)
                comparison['candidateLateRecipeAffinity'] = policy['lateRecipeAffinity']
                comparison['referenceOperationCount'] = len(policy['monthEndRouteTailMs'])
                if 'monthEndLotCredits' in policy:
                    comparison['additionalLotCount'] = len(policy['monthEndLotCredits'])
                    comparison['closingRecipeAffinityFrom'] = policy['closingRecipeAffinityFrom']
                    comparison['closingRecipeAffinity'] = policy['closingRecipeAffinity']
                    comparison['postMonthRecipeAffinity'] = policy['postMonthRecipeAffinity']
                month_end_comparison = comparison
            elif phase == 'ga-month-end-polish':
                polish_comparison = comparison
            else:
                delivery_comparison = comparison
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
        if aggregate:
            totals = overall_objective(result)
            row = trials[-1]
            row.update(wholeScheduleChangeovers=-totals[2], overallRankKey=list(totals),
                       proposalGuideAccepted=accepted, accepted=False)
            review_overall(result, decoded, policy, len(trials), 'charged-trial', row)
        graph_report = result.get('cpReassignment')
        if graph_report is not None:
            trials[-1]['cpReassignment'] = {key: value for key, value in graph_report.items() if key != 'moves'}
        if accepted:
            best, best_policy, best_window, best_score = result, policy, window, score
            best_trial = len(trials)
        feedback = schedule_feedback(result) if algorithm == 'ga' and policy is not None else None
        return score, feedback, result

    def review_overall(result, decoded, policy, number, source, row):
        nonlocal overall_draft
        from diagnostics import inspect_run

        totals = overall_objective(result)
        if overall_draft is not None and totals <= overall_draft['score']:
            return
        findings, _ = inspect_run({'input': data, 'result': result})
        hard = [item for item in findings if item['code'].startswith('R')]
        row['hardViolations'] = hard
        if not hard:
            overall_draft = {'result': result, 'decoded': decoded, 'policy': policy,
                             'trial': number, 'source': source, 'score': totals}
            row['accepted'] = True

    def evaluate_delivery_candidate(generation, remaining, proposed):
        nonlocal delivery_parent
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
        if not late or not _has_staggered_releases(reference['start'],
                                                   (lot['release'] for lot in reference['lots'])):
            return 0

        delivery_parent = policy, window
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

    def review_month_end_budget(remaining_budget):
        nonlocal reserve_month_end, polish_reserved
        if not reserve_month_end:
            return remaining_budget
        incumbent = trials[best_trial - 1]
        guided_product = (incumbent['phase'] == 'ga-guided' and incumbent['move'].startswith('raise-product:')
                          and any(weight < 0 for weight in best_policy.get('productBias', {}).values()))
        incomplete = best['metrics']['unscheduledLots'] > 0
        if polish_reserved and (not guided_product or incomplete):
            polish_reserved = False
            month_end_budget['polishSkipReason'] = (
                'incomplete-route' if incomplete else 'no-guided-product-incumbent')
            return remaining_budget + 1
        if guided_product:
            return remaining_budget
        reserve_month_end = False
        month_end_budget['skipReason'] = 'no-guided-product-incumbent'
        return remaining_budget + cross_policy_slots

    # The original scheduler is always included as an incumbent. Thus search
    # cannot worsen the objective for the same input and BAKE windows.
    for window in (windows[:1] if algorithm == 'ga' else windows):
        evaluate(window, None, 'baseline')
    baseline = summary(best)
    convergence = []
    if algorithm == 'ga':
        reserved = cross_policy_slots + int(polish_reserved) if reserve_month_end else 0
        ga_budget = baseline_budget if baseline_budget is not None else budget - reserved
        review = review_month_end_budget if reserve_month_end and baseline_budget is None else None
        convergence = evolve(data, windows, seed, population, ga_budget - len(trials), evaluate,
                             refine=refine, review_budget=review,
                             delivery_candidate=evaluate_delivery_candidate if protect_delivery else None)
        if month_end_budget is not None:
            month_end_budget.update(referenceEvaluations=len(trials),
                                    reservedCandidates=(cross_policy_slots + int(polish_reserved)
                                                        if reserve_month_end else 0))
        if reserve_month_end and best_policy and best['metrics']['changeovers']:
            affinity = best_policy.get('recipeAffinity', 0)
            if 0 <= affinity < 1:
                reference, number, parent, window = best, best_trial, best_policy, best_window
                references = [(reference, number)]
                alternative = None
                if cross_policy and delivery_parent:
                    comparison_parent, comparison_window = delivery_parent
                    bias = dict(comparison_parent.get('productBias', {}))
                    raised = [ppn for ppn, weight in bias.items() if weight < 0]
                    weak = schedule_feedback(reference).weak_products
                    if raised or weak:
                        ppn = min(raised, key=lambda product: (bias[product], product)) if raised else weak[0]
                        original_bias = bias.get(ppn, 0)
                        # If GA already decoded this policy, try one stronger distinct reference.
                        for adjustment in (0.25, 0.50):
                            bias[ppn] = round(original_bias - adjustment, 2)
                            comparison_policy = dict(comparison_parent, productBias=bias)
                            evaluated = evaluate(comparison_window, comparison_policy, 'ga-month-end-reference',
                                                 'raise-reference-product:' + ppn)
                            if evaluated is not None:
                                _, _, alternative = evaluated
                                references.append((alternative, len(trials)))
                                break
                candidate = _month_end_policy(reference, parent, alternative)
                if candidate is not None:
                    phase = 'ga-month-end-cross-policy' if alternative is not None else 'ga-month-end'
                    evaluate(window, candidate, phase, 'prioritize-reference-route-tail', references=references)
        if polish_reserved:
            if (month_end_comparison is not None and month_end_comparison['selected']
                    and month_end_comparison['phase'] == 'ga-month-end-cross-policy'):
                candidate, targets = _month_end_polish(best, best_policy)
                if candidate is not None:
                    evaluate(best_window, candidate, 'ga-month-end-polish', 'prioritize-near-month-end-lots',
                             references=[(best, best_trial)])
                    if polish_comparison is not None:
                        polish_comparison['targetLots'] = [
                            {'lotKey': lot['key'], 'ppn': lot['prod'], 'wafers': lot['wafer']} for lot in targets]
                else:
                    month_end_budget['polishSkipReason'] = 'no-late-lot-near-cutoff'
            else:
                month_end_budget['polishSkipReason'] = 'no-accepted-cross-policy'
        if month_end_budget is not None and month_end_comparison is None and not month_end_budget['skipReason']:
            month_end_budget['skipReason'] = 'no-eligible-reference'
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
    reassign = (algorithm == 'ga' and cp_reassignment and
                month_end_comparison is not None and month_end_comparison['selected'])
    replay_options = dict(options, bakeWindowHours=best_window, explainChanges=True,
                          _reassignCpAfterDecode=reassign, _reassignCpBlocksAfterDecode=algorithm == 'ga' and cp_blocks,
                          _captureDecodedContext=options.get('borrowTwoWaferGrace', False) or (algorithm == 'ga' and (
                              cp_exchange or cp_iterative or cp1_deadline or lot_delivery_repair)))
    selected = simulate(data, replay_options, best_policy)
    selected_score = objective(selected)
    reassignment = selected.pop('cpReassignment', None)
    block_reassignment = selected.pop('cpBlockReassignment', None)
    graph_in_selected_trial = best.get('cpReassignment')
    if graph_in_selected_trial is not None:
        if (reassignment is None or
                any(reassignment.get(key) != graph_in_selected_trial.get(key)
                    for key in ('moves', 'before', 'after', 'deliveryGainsByPpn', 'graphEvaluations', 'skipReason'))):
            raise AssertionError('CP 局部重排的诊断回放与选中试排不一致')
    stages = [block_reassignment]
    if graph_in_selected_trial is None:
        stages.append(reassignment)
    applied = [stage for stage in stages if stage and stage['applied']]
    if applied:
        delivery_gains = Counter()
        for stage in applied:
            delivery_gains.update(stage['deliveryGainsByPpn'])
        if (_delivery_shortfalls(selected, best) or _delivery_shortfalls(best, selected) != delivery_gains or
                selected_score[1] != best_score[1] + sum(stage['completedWaferGain'] for stage in applied)
                or selected_score[2] != best_score[2] or selected_score[5] < best_score[5]
                or selected_score[3] != best_score[3] + sum(stage['monthlySavings'] for stage in applied)
                or _whole_schedule_changeovers(selected) !=
                _whole_schedule_changeovers(best) - sum(stage['wholeScheduleSavings'] for stage in applied)):
            raise AssertionError('CP 局部重排与交付或换线统计不一致')
    elif selected_score != best_score or selected['productStats'] != best['productStats']:
        raise AssertionError('诊断回放与所选候选评分不一致')
    cp_start_report = None
    cp_start_overall = {}
    selected_policy = best_policy
    if algorithm == 'ga' and cp_start_refinement:
        selected, cp_start_report, selected_policy = _try_cp_start_refinement(
            data, replay_options, selected, best_policy, best_trial, simulate,
            review=(lambda result, policy, number: review_overall(
                result, result.get('_decodedContext'), policy, number, 'cp-start-refinement', cp_start_overall))
            if aggregate else None)
    parameters = copy.deepcopy(selected_policy)
    for keyed_parameter in ('operationBias', 'monthEndRouteTailMs'):
        if parameters and keyed_parameter in parameters:
            parameters[keyed_parameter] = [[*key, value] for key, value in parameters[keyed_parameter].items()]
    best = selected
    best['trials'] = trials
    best['optimization'] = {
        'algorithm': algorithm, 'version': 13,
        'gaDeliveryProtection': protect_delivery if algorithm == 'ga' else None,
        'gaDualReference': dual_reference if algorithm == 'ga' else None,
        'deliveryComparison': delivery_comparison,
        'gaMonthEndRefinement': month_end_refinement if algorithm == 'ga' else None,
        'monthEndComparison': month_end_comparison,
        'gaMonthEndCrossPolicy': cross_policy if algorithm == 'ga' else None,
        'monthEndBudget': month_end_budget,
        'gaMonthEndPolish': polish if algorithm == 'ga' else None,
        'monthEndPolishComparison': polish_comparison,
        'gaCpReassignment': cp_reassignment if algorithm == 'ga' else None,
        'cpReassignment': reassignment,
        'gaCpBlocks': cp_blocks if algorithm == 'ga' else None,
        'cpBlockReassignment': block_reassignment,
        'cpGraphEvaluations': {
            'candidates': sum(trial.get('cpReassignment', {}).get('graphEvaluations', 0) for trial in trials),
            'diagnosticReplay': reassignment['graphEvaluations'] if reassignment else 0,
        },
        'gaRefinement': refine if algorithm == 'ga' else None,
        'gaCpStartRefinement': cp_start_refinement if algorithm == 'ga' else None,
        'cpStartRefinement': cp_start_report,
        'gaCpCrossPlatformExchange': cp_exchange if algorithm == 'ga' else None,
        'gaCpIterativeRefinement': cp_iterative if algorithm == 'ga' else None,
        'gaCp1DeadlineRefinement': cp1_deadline if algorithm == 'ga' else None,
        'gaLotDeliveryRepair': lot_delivery_repair if algorithm == 'ga' else None,
        'gaLotSuffixCardRepair': lot_suffix_card if algorithm == 'ga' else None,
        'gaLotFinalCpRepair': lot_final_cp if algorithm == 'ga' else None,
        'gaLotSameStateBackfill': lot_same_state_backfill if algorithm == 'ga' else None,
        'gaCriticalFinishCardReuse': critical_finish_card if algorithm == 'ga' else None,
        'gaSameProductFinalCpSwap': same_product_swap if algorithm == 'ga' else None,
        'objective': 'leximin-attainment, wafers, scheduled-lots, changeovers, preparation-time, makespan',
        'evaluations': len(trials), 'decodes': len(trials) + 1, 'evaluationBudget': budget,
        'totalDecodes': len(trials) + 1 + (cp_start_report['extraDecodes'] if cp_start_report else 0),
        'localSearchBudget': iterations if algorithm == 'search' else None,
        'seed': seed if algorithm == 'ga' else None, 'populationSize': population if algorithm == 'ga' else None,
        'convergence': convergence, 'selectedTrial': best_trial,
        'selectedPlanStage': 'cp-start-refinement' if cp_start_report and cp_start_report['selected'] else 'diagnostic-replay',
        'selectedPolicy': selected_policy['name'] if selected_policy else 'legacy',
        'selectedPolicyParameters': parameters,
        'baseline': baseline, 'selected': summary(best),
        'globalOptimalityProven': False,
    }
    if aggregate:
        ranked = sorted((i for i, row in enumerate(trials) if not row.get('hardViolations')),
                        key=lambda i: trials[i]['overallRankKey'], reverse=True)
        for place, index in enumerate(ranked, 1):
            trials[index]['overallRank'] = place
        best['_overallDraft'] = overall_draft
        best['optimization'].update(version=14, objective=OVERALL_MPS,
                                    objectiveOrder=['completedWafers', 'monthlyChangeovers', 'wholeScheduleChangeovers',
                                                    'lastLotEnd', 'occupiedThrough'],
                                    proposalGuide='previous-release-policy-portfolio',
                                    bestChargedTrial=ranked[0] + 1 if ranked else None,
                                    cpStartOverallComparison=cp_start_overall or None)
        best['optimization']['baseline'].update(totalMps=best['metrics']['totalWafers'],
            wholeScheduleChangeovers=trials[0]['wholeScheduleChangeovers'])
    return best
