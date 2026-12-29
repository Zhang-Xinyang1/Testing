"""Bring an eligible late Lot's last one or two CP operations forward together."""

import math
import time
from collections import Counter
from itertools import chain, islice
from typing import NamedTuple

from cp_delivery import Edit, _apply_edit
from cp_exchange import _elapsed, _metrics
from cp_reassignment import MINUTE_MS, ScheduleGraph, _wip_protection
from lot_delivery_repair import RepairSearch
from schedule_ranking import graph_rank

MAX_TARGETS = 24
MAX_POSITIONS = 12_000
BEAM_WIDTH = 24
MAX_TRIALS = 4


class Placement(NamedTuple):
    node: int
    resource: int
    start: float
    end: float
    setup: float


def _targets(graph, plan):
    targets = []
    for lot, route in graph.lot_routes:
        if plan.end[route[-1]] < graph.cutoff:
            continue
        bake_index = next((i for i in range(len(route) - 1, -1, -1)
                           if graph.operations[route[i]].kind == 'bake'), None)
        if bake_index is None:
            continue
        prefix, tail = route[:bake_index + 1], route[bake_index + 1:]
        moves = tuple(key for key in tail if graph.operations[key].kind == 'cp')
        minimum = plan.end[prefix[-1]] + sum(graph.operations[key].processing for key in tail)
        if 1 <= len(moves) <= 2 and minimum < graph.cutoff:
            targets.append((lot, prefix, tail, moves, minimum))
    return sorted(targets, key=lambda row: (row[0]['complete'], -row[0]['wafer'], row[0]['key']))


def _slots(search, lines, key, ready, chosen, counts):
    graph = search.graph
    state = graph.operations[key].state
    processing = graph.operations[key].processing
    for resource, machine in enumerate(graph.machines):
        if not search.can_run(key, resource):
            continue
        additions = [p for p in chosen if p.resource == resource]
        line = sorted((*lines[resource], *additions), key=lambda p: (p.start, p.node)) if additions else lines[resource]
        anchor = graph.cp_anchors.get(resource)
        free, prior = anchor or (graph.start, (machine['initialRecipe'], machine['initialCard']))
        for index, following in enumerate((*line, None)):
            if counts['positionsChecked'] == MAX_POSITIONS:
                return
            counts['positionsChecked'] += 1
            earliest = max(ready, free)
            if earliest >= graph.cutoff:
                break
            empty = not index and not anchor and graph.initial_empty[machine['id']]
            _, recipe, card = graph.setup(prior, state, empty)
            setup = recipe + card
            begin = graph.gap(machine['_blocks'], earliest, setup + processing, True)
            end = begin + setup + processing
            # Allow the following preparation to be recomputed on the full graph.
            if end < graph.cutoff and (following is None or end <= following.start):
                counts['positionsFitIncoming'] += 1
                yield Placement(key, resource, begin + setup, end, setup)
            if following is not None:
                free, prior = following.end, graph.operations[following.node].state


def _plans(search, lines, prefix, tail, moves, counts):
    graph, reference = search.graph, search.reference
    if any(not search.can_run(key, graph.assigned[key]) for key in moves):
        return []
    paths = [(reference.end[prefix[-1]], ())]
    for key in tail:
        op = graph.operations[key]
        if op.kind != 'cp':
            paths = [(last + op.processing, chosen) for last, chosen in paths
                     if last + op.processing < graph.cutoff]
            continue
        found = [(p.end, (*chosen, p)) for ready, chosen in paths
                 for p in _slots(search, lines, key, ready, chosen, counts)]
        found.sort(key=lambda pair: (pair[0], sum(p.setup for p in pair[1]),
                                     sum(graph.assigned[p.node] != p.resource for p in pair[1])))
        unique = {}
        for end, chosen in found:
            signature = tuple((p.resource, p.start) for p in chosen)
            unique.setdefault(signature, (end, chosen))
            if len(unique) == BEAM_WIDTH:
                break
        paths = list(unique.values())
        if not paths:
            break
    return paths


def _candidates(search, targets, counts):
    graph = search.graph
    baseline = [[Placement(k, resource, graph.operations[k].task['start'],
                           search.reference.end[k], 0) for k in chain]
                for resource, chain in enumerate(graph.chains[:len(graph.machines)])]
    result = []
    for lot, prefix, tail, moves, lower_bound in targets[:MAX_TARGETS]:
        if counts['positionsChecked'] == MAX_POSITIONS:
            break
        counts['targetsChecked'] += 1
        lines = [[p for p in line if p.node not in moves] for line in baseline]
        for end, chosen in _plans(search, lines, prefix, tail, moves, counts):
            moved = [p for p in chosen if (p.resource, p.start) !=
                     (graph.assigned[p.node], graph.operations[p.node].task['start'])]
            if not moved:
                continue
            affected = {p.resource for p in chosen} | {graph.assigned[key] for key in moves}
            chains = {}
            for resource in sorted(affected):
                line = sorted((*lines[resource], *(p for p in chosen if p.resource == resource)),
                              key=lambda p: (p.start, p.node))
                nodes = [p.node for p in line]
                if nodes != graph.chains[resource]:
                    chains[resource] = nodes
            if not chains:
                continue
            signature = tuple((resource, tuple(nodes)) for resource, nodes in chains.items())
            edit = Edit(chains, {p.node: p.resource for p in chosen}, {}, signature)
            rank = (lot['complete'], -len(moved), end, sum(p.setup for p in moved), lot['key'])
            result.append((rank, edit, lot, prefix, tail, chosen, lower_bound))
            counts['proposedPaths'] += 1
    seen = set()
    for item in sorted(result, key=lambda row: row[0]):
        signature = item[1].order
        if signature not in seen:
            seen.add(signature)
            yield item[1:]


def _move_details(graph, plan, chosen, phase):
    details = []
    for p in chosen:
        op = graph.operations[p.node]
        src = graph.assigned[p.node]
        if src != p.resource or plan.begin[p.node] != op.task['blockStart']:
            details.append({'action': 'final-cp-tail-insert' if phase == 'final-cp-tail' else 'same-state-backfill',
                            'lotId': op.task['lotId'],
                            'lotKey': op.task['lotKey'], 'step': op.task['step'], 'opIndex': op.task['opIndex'],
                            'fromMachine': graph.machines[src]['id'], 'toMachine': graph.machines[p.resource]['id'],
                            'beforeStart': op.task['start'], 'beforeEnd': op.task['end'],
                            'afterStart': plan.end[p.node] - op.processing, 'afterEnd': plan.end[p.node]})
    return details


def _card_details(graph, plan, change, op):
    key, card, following, entrance, outgoing = change
    task = op.task
    machine = graph.machines[graph.assigned[key]]['id']
    return {'action': 'reuse-successor-card', 'lotId': task['lotId'], 'lotKey': task['lotKey'],
            'step': task['step'], 'opIndex': task['opIndex'], 'fromMachine': machine, 'toMachine': machine,
            'fromCard': op.state[1], 'toCard': card, 'successorStep': graph.operations[following].task['step'],
            'entrancePreparationSavedMinutes': entrance / MINUTE_MS,
            'successorPreparationSavedMinutes': outgoing / MINUTE_MS,
            'beforeStart': task['start'], 'beforeEnd': task['end'],
            'afterStart': plan.end[key] - op.processing, 'afterEnd': plan.end[key]}


def repair_final_cp(ctx, gap, *, budget, protected_lots=(), same_state_backfill=False, critical_card_reuse=False):
    """Use only the remaining delivery-repair graph allowance, including calibration."""
    started = time.perf_counter()
    report = {'applied': False, 'graphEvaluations': 0, 'calibrationEvaluations': 0, 'extraFullDecodes': 0,
              'remainingGraphBudget': budget, 'positionsChecked': 0, 'positionBudget': MAX_POSITIONS}
    if budget < 2:
        return dict(report, skipReason='shared-graph-budget-exhausted', runtimeMs=_elapsed(started))
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route', runtimeMs=_elapsed(started))
    if not any(lot['complete'] >= ctx['monthEnd'] for lot in ctx['lots']):
        return dict(report, skipReason='no-late-lots', runtimeMs=_elapsed(started))
    locked, anchors, wip = _wip_protection(ctx)
    if wip['unsupported']:
        return dict(report, skipReason='unresolved-wip', runtimeMs=_elapsed(started))
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    report['graphBuildMs'] = _elapsed(started)
    calibration_started = time.perf_counter()
    reference = graph.calculate()
    report.update(calibrationEvaluations=1, calibrationMs=_elapsed(calibration_started))
    original_span = max(op.task['end'] for op in graph.operations)
    if (reference is None or reference.span != original_span or any(
            begin != op.task.get('blockStart', op.task['start']) or
            end != (op.task['release'] if op.kind == 'bake' else op.task['end'])
            for op, begin, end in zip(graph.operations, reference.begin, reference.end))):
        return dict(report, skipReason='reference-graph-mismatch', runtimeMs=_elapsed(started))
    trial_budget = min(MAX_TRIALS, budget - 1)
    search = RepairSearch(graph, reference, trial_budget)
    report['before'] = _metrics(search.baseline, search.monthly, search.whole, search.last, reference.span)
    report['before']['lastResourceEnd'] = search.resource_end
    report['after'] = dict(report['before'])
    report['evaluationBudget'] = trial_budget
    targets = _targets(graph, reference)
    report['eligibleTargets'] = len(targets)
    if not targets and not critical_card_reuse:
        return dict(report, skipReason='no-month-feasible-final-cp-tail', runtimeMs=_elapsed(started))
    month_lots = {key: route[-1] for key, route in search.routes.items()
                  if reference.end[route[-1]] < graph.cutoff}
    held = [month_lots[key] for key in protected_lots if key in month_lots]
    oven_nodes = [key for key, op in enumerate(graph.operations) if op.kind == 'bake']
    shared_bakes = [key for key in oven_nodes if len(graph.operations[key].task['lots']) > 1]
    counts = Counter()
    backfill_counts = Counter()
    card_counts = Counter()
    rejected = Counter()
    attempts = []
    generation_started = time.perf_counter()
    ordinary = (('final-cp-tail', candidate) for candidate in _candidates(search, targets, counts))
    followup = ()
    if same_state_backfill:
        from same_state_backfill import MAX_CHECKS, backfill_candidates

        def same_state_candidates():
            clock = time.perf_counter()
            candidates = list(backfill_candidates(search, targets, Placement, backfill_counts))
            backfill_counts['generationMs'] = _elapsed(clock)
            yield from (('same-state-backfill', candidate) for candidate in candidates)

        followup = same_state_candidates()
    card_candidates = ()
    if critical_card_reuse:
        from critical_finish_card import MAX_TARGETS as CARD_TARGET_LIMIT, critical_card_candidates

        def card_choices():
            clock = time.perf_counter()
            candidates = list(critical_card_candidates(search, card_counts))
            card_counts['generationMs'] = _elapsed(clock)
            yield from (('critical-finish-card', candidate) for candidate in candidates)

        card_candidates = card_choices()
    selected = None
    for phase, (edit, lot, prefix, tail, chosen, lower) in islice(chain(ordinary, followup, card_candidates), trial_budget):
        card_change = edit.order if phase == 'critical-finish-card' else None
        if card_change:
            key, card, _, _, _ = card_change
            original = graph.operations[key]
            revised = original._replace(state=(original.state[0],card))
            graph.operations[key] = revised
        try:
            plan = search.trial(edit, phase)
        finally:
            if card_change:
                graph.operations[key] = original
        _, last, delivery, failures = search.assess(plan)
        if plan is not None and search.aggregate and not search.improves(plan):
            failures.append('overall-objective')
        if plan is not None and not search.aggregate:
            if plan.end[tail[-1]] >= graph.cutoff or delivery <= 0:
                failures.append('target-still-late')
            if any(plan.end[key] >= graph.cutoff for key in month_lots.values()):
                failures.append('month-lot-exit')
            if any(plan.end[key] != reference.end[key] for key in held):
                failures.append('previously-rescued-lot-time')
            if any(plan.begin[key] != reference.begin[key] or plan.end[key] != reference.end[key] for key in prefix):
                failures.append('target-prefix-time')
            if any(plan.begin[node] != reference.begin[node] for node in (oven_nodes if card_change else shared_bakes)):
                failures.append('bake-time' if card_change else 'shared-bake-time')
            if phase == 'same-state-backfill':
                right, = edit.order
                if (plan.end[chosen[-1].node] > edit.detail['backfillLatestEnd'] or
                        (right is not None and plan.end[right] > reference.end[right])):
                    failures.append('backfill-window')
        attempt = {'lotId': lot['id'], 'lotKey': lot['key'], 'rejected': failures, 'phase': phase, **edit.detail}
        if not card_change:
            attempt.update(bakeRelease=reference.end[prefix[-1]], earliestByPureTime=lower)
        if plan is not None:
            attempt['adjustments'] = ([_card_details(graph, plan, card_change, original)] if card_change else
                                      _move_details(graph, plan, chosen, phase))
            attempt['after'] = _metrics(plan.completed, plan.monthly, plan.whole, last, plan.span)
        attempts.append(attempt)
        if failures:
            rejected.update(failures)
            continue
        score = graph_rank(graph, plan)
        if selected is None or score > selected[0]:
            selected = (score, phase, edit, lot, plan, last, attempt,
                        (key, card, original, revised) if card_change else None)
        if not search.aggregate:
            break
    if selected:
        _, phase, edit, lot, plan, last, attempt, card_move = selected
        entered = [{'lotId': search.lots[key]['id'], 'lotKey': key, 'ppn': search.lots[key]['prod'],
                    'wafer': search.lots[key]['wafer'], 'oldComplete': reference.end[route[-1]],
                    'complete': plan.end[route[-1]]}
                   for key, route in search.routes.items()
                   if plan.end[route[-1]] < graph.cutoff <= reference.end[route[-1]]]
        _apply_edit(graph, edit)
        if card_move:
            key, card, original, revised = card_move
            graph.operations[key] = revised
            original.task['card'] = card
        graph.apply(plan)
        stage = {'final-cp-tail': 'lot-final-cp-tail-repair',
                 'same-state-backfill': 'lot-same-state-backfill',
                 'critical-finish-card': 'lot-critical-finish-card-reuse'}[phase]
        report.update(applied=True, solutionStage=stage, after=attempt['after'],
                      move={'lotId': lot['id'], 'adjustments': attempt['adjustments'], **edit.detail}, newMonthLots=entered,
                      lostMonthLots=[], deliveryGainsByPpn=dict(plan.completed - search.baseline))
        report['after']['lastResourceEnd'] = search.last_resource_end(plan)
    report.update(counts, graphEvaluations=search.report['graphEvaluations'], graphEvaluationMs=round(1000 * search.graph_seconds, 2),
                  graphEvaluationsByPhase=dict(search.evaluations), rejected=dict(rejected), attempts=attempts,
                  candidateGenerationAndScoringMs=max(0, round(_elapsed(generation_started) - 1000 * search.graph_seconds, 2)),
                  runtimeMs=_elapsed(started))
    if same_state_backfill:
        report['sameStateBackfill'] = {'positionBudget': MAX_CHECKS, 'positionsChecked': 0, **backfill_counts,
                                      'graphEvaluations': search.evaluations['same-state-backfill']}
        if 'generationMs' not in backfill_counts:
            reason = 'earlier-tail-solution-adopted' if report['applied'] else 'shared-graph-budget-exhausted'
            report['sameStateBackfill']['skipReason'] = reason
    if critical_card_reuse:
        report['criticalFinishCardReuse'] = {'targetLimit': CARD_TARGET_LIMIT, 'targetsChecked': 0, **card_counts,
                                             'graphEvaluations': search.evaluations['critical-finish-card']}
        if 'generationMs' not in card_counts:
            reason = 'earlier-tail-solution-adopted' if report['applied'] else 'shared-graph-budget-exhausted'
            report['criticalFinishCardReuse']['skipReason'] = reason
    if not report['applied']:
        report['skipReason'] = 'no-protected-final-cp-delivery-gain'
    return report
