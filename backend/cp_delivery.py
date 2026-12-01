"""Protected sequence changes on a decoded CP and BAKE schedule."""
import math
import time
from bisect import bisect_left
from collections import Counter
from itertools import groupby, islice, zip_longest
from typing import NamedTuple

from cp_exchange import MAX_GRAPH_NODE_VISITS, _elapsed, _metrics
from cp_reassignment import DAY_MS, ScheduleGraph, _wip_protection


class Edit(NamedTuple):
    chains: dict
    assignments: dict
    detail: dict
    order: tuple


def _merge_edits(graph, report):
    """Try both directions for successive appearances of the same state."""
    for resource, chain in enumerate(graph.chains[:len(graph.machines)]):
        if resource in graph.locked_cp:
            continue
        runs = [list(run) for _, run in groupby(chain, key=lambda key: graph.operations[key].state)]
        previous = {}
        for right, block in enumerate(runs):
            state = graph.operations[block[0]].state
            left = previous.get(state)
            previous[state] = right
            if left is None or not all(state) or graph.operations[block[-1]].task['start'] >= graph.cutoff:
                continue
            for direction, moving, unchanged, segments in (
                ('later-block-forward', block, runs[left], runs[:left+1] + [block] + runs[left+1:right] + runs[right+1:]),
                ('earlier-block-back', runs[left], block, runs[:left] + runs[left+1:right] + [runs[left]] + runs[right:]),
            ):
                detail = {'machine': graph.machines[resource]['id'], 'recipe': state[0], 'card': state[1],
                          'gapRuns': right - left - 1, 'direction': direction, 'fixedEnd': len(unchanged),
                          'moved': [{'lot': graph.operations[key].task['lotId'],
                                     'step': graph.operations[key].task['step']} for key in moving]}
                yield Edit({resource: [key for run in segments for key in run]}, {}, detail,
                           (resource, left, right, direction))


def _cp1_targets(graph, report):
    eligible = []
    skipped = Counter()
    for lot, route in graph.lot_routes:
        cp1 = graph.operations[route[0]]
        if cp1.kind != 'cp' or cp1.task['step'] != 'CP1':
            if lot['complete'] >= graph.cutoff:
                skipped['no-leading-cp1'] += 1
            continue
        tail = sum(graph.operations[key].processing for key in route[1:])
        latest = graph.cutoff - tail
        if lot['complete'] < graph.cutoff:
            continue
        source = graph.assigned[route[0]]
        if source in graph.locked_cp:
            skipped['fixed-cp-resource'] += 1
            continue
        ready = graph.release[route[0]]
        if ready + cp1.processing >= latest:
            skipped['processing-cannot-fit'] += 1
            continue
        preferred = graph.cutoff - (lot['complete'] - cp1.task['end'])
        if max(graph.start, ready) + cp1.processing >= preferred:
            skipped['observed-tail-needs-shorter-wait'] += 1
            preferred = (ready + cp1.processing + latest) / 2
        eligible.append((lot, route[0], source, latest, preferred))
    eligible.sort(key=lambda row: (row[0]['complete'], -row[0]['wafer'], row[0]['key']))
    report['eligibleLots'] = len(eligible)
    report['lotFilters'] = dict(skipped)
    return eligible


def _cp1_edits(graph, report):
    # Limit the size of the proposal catalog in addition to the full graph budget.
    targets = _cp1_targets(graph, report)[:24]
    chains = graph.chains[:len(graph.machines)]
    times = [[graph.operations[key].task['blockStart'] for key in chain] for chain in chains]
    month_late = {lot['key'] for lot, _ in graph.lot_routes if lot['complete'] >= graph.cutoff}
    slot_budget = min(24_000, max(840, MAX_GRAPH_NODE_VISITS // max(1, len(graph.operations)) * 5))
    slot_checks = 0
    slots_per_lot = slot_budget // max(1, len(targets))
    options = []
    for lot, key, source, latest, preferred in targets:
        op = graph.operations[key]
        old = op.task
        original = chains[source]
        old_index = original.index(key)
        removed = original[:old_index] + original[old_index+1:]
        ready = graph.release[key]
        proposals = []
        checks = 0
        for target, machine in enumerate(graph.machines):
            if (target in graph.locked_cp or not machine['available'] or machine['type'] not in lot['allowedTypes']
                    or (machine['id'], old['recipe']) in graph.banned):
                continue
            line = removed if target == source else chains[target]
            clocks = times[source][:old_index] + times[source][old_index+1:] if target == source else times[target]
            for pos in range(bisect_left(clocks, max(ready - DAY_MS, preferred - 5 * DAY_MS)), len(line)+1):
                if checks >= slots_per_lot:
                    break
                checks += 1
                next_key = line[pos] if pos < len(line) else None
                if target == source and pos >= old_index:
                    break
                next_task = graph.operations[next_key].task if next_key is not None else None
                last = graph.operations[line[pos-1]] if pos else None
                prior, state = graph.cp_anchors.get(target, (graph.start, (machine['initialRecipe'], machine['initialCard'])))
                if last is not None:
                    prior, state = last.task['end'], last.state
                if prior >= min(preferred, old['blockStart']):
                    break
                if next_task and next_task['start'] < ready:
                    continue
                if next_task and next_task['blockStart'] < preferred - 5 * DAY_MS:
                    continue
                empty = not pos and target not in graph.cp_anchors and graph.initial_empty[machine['id']]
                _, recipe, card = graph.setup(state, op.state, empty)
                duration = recipe + card + op.processing
                estimated = graph.gap(machine['_blocks'], max(ready, prior), duration, True) + duration
                if estimated >= min(latest, old['end']):
                    continue
                gain = (graph.insertion_cost(removed, old_index, key, source) -
                        graph.insertion_cost(line, pos, key, target))
                detail = {'lotId': lot['id'], 'lotKey': lot['key'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                          'fromMachine': old['machine'], 'toMachine': machine['id'],
                          'originalCp1End': old['end'], 'latestCp1EndExclusive': latest,
                          'targetCp1EndExclusive': preferred, 'estimatedCp1End': estimated}
                score = (estimated >= preferred, -gain, abs(estimated - preferred), target, pos)
                proposals.append((score, target, pos, detail))
        slot_checks += checks
        chosen = []
        for _, target, pos, detail in sorted(proposals, key=lambda row: row[0])[:12]:
            line = removed if target == source else chains[target]
            placed = line[:pos] + [key] + line[pos:]
            placed_detail = dict(detail, direction='insert')
            chosen.append(Edit({source: removed, target: placed}, {key: target}, placed_detail,
                               (key, target, pos, 'insert')))
        # Try an earlier margin and exchanging positions with an already late Lot.
        alternates = sorted(proposals, key=lambda row: (row[3]['estimatedCp1End'], row[0]))[:3]
        used = {edit.order for edit in chosen}
        for _, target, pos, detail in alternates:
            order = (key, target, pos, 'insert')
            if order not in used:
                line = removed if target == source else chains[target]
                chosen.append(Edit({source: removed, target: line[:pos] + [key] + line[pos:]}, {key: target},
                                   dict(detail, direction='early-insert'), order))
        swap_choices = sorted((row for row in proposals if row[1] == source and
                               graph.operations[original[row[2]]].task['lotKey'] in month_late), key=lambda row: row[0])[:3]
        for _, target, pos, detail in swap_choices:
            swapped = original.copy()
            partner = graph.operations[swapped[pos]].task
            swapped[pos], swapped[old_index] = key, swapped[pos]
            chosen.append(Edit({source: swapped}, {key: target},
                               dict(detail, direction='exchange', exchangedLot=partner['lotId'], exchangedStep=partner['step']),
                               (key, target, pos, 'exchange')))
        options.append(chosen[:8] + chosen[12:] + chosen[8:12])
    report.update(positionBudget=slot_budget, positionsChecked=slot_checks)
    report['rankedPositions'] = sum(map(len, options))
    for proposals in zip_longest(*options):
        yield from (edit for edit in proposals if edit is not None)


def merge_cp_campaigns(ctx, gap, *, budget=600):
    return _protected_sequence_search(ctx, gap, _merge_edits, budget)


def advance_cp1_deadlines(ctx, gap, *, budget=216):
    return _protected_sequence_search(ctx, gap, _cp1_edits, budget)


def _protected_sequence_search(ctx, gap, edits, budget):
    started = time.perf_counter()
    report = {'applied': False, 'graphEvaluations': 0, 'protectedImprovements': 0, 'rejected': {}}
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route', runtimeMs=_elapsed(started))
    locked, anchors, protection = _wip_protection(ctx)
    if protection['unsupported']:
        return dict(report, skipReason='unresolved-wip', wipProtection=protection, runtimeMs=_elapsed(started))
    if ctx['wip']:
        report['wipProtection'] = protection
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    credited, monthly, whole, last = graph.original_score()
    occupied = max([last] + [op.task['end'] for op in graph.operations])
    report['before'] = _metrics(credited, monthly, whole, last, occupied)
    report['after'] = dict(report['before'])
    unchanged = graph.calculate()
    report['calibrationEvaluations'] = 1
    if (unchanged is None or (unchanged.completed, unchanged.monthly, unchanged.whole,
                              max(unchanged.end[route[-1]] for _, route in graph.lot_routes), unchanged.span)
            != (credited, monthly, whole, last, occupied)):
        return dict(report, skipReason='reference-graph-mismatch', runtimeMs=_elapsed(started))
    cap = min(budget, MAX_GRAPH_NODE_VISITS // max(1, len(graph.operations)))
    report['evaluationBudget'] = cap
    if not cap:
        return dict(report, skipReason='graph-budget-exhausted', runtimeMs=_elapsed(started))
    rejected = Counter()
    best = None
    for edit in islice(edits(graph, report), cap):
        previous = _apply_edit(graph, edit)
        candidate = graph.calculate()
        _apply_edit(graph, previous)
        report['graphEvaluations'] += 1
        if candidate is None:
            rejected['frozen-predecessor' if graph.fixed_predecessor_conflict else 'cyclic'] += 1
            continue
        if 'latestCp1EndExclusive' in edit.detail:
            finish = candidate.end[edit.order[0]]
            if finish >= min(edit.detail['latestCp1EndExclusive'], edit.detail['originalCp1End']):
                rejected['cp1-not-advanced-in-time'] += 1
                continue
            edit.detail['candidateCp1End'] = finish
        last_lot = max(candidate.end[route[-1]] for _, route in graph.lot_routes)
        if any(candidate.completed[ppn] < wafers for ppn, wafers in credited.items()):
            rejected['product-delivery'] += 1
        elif candidate.monthly > monthly or candidate.whole > whole:
            rejected['changeovers'] += 1
        elif last_lot > last or candidate.span > occupied:
            rejected['end-boundary'] += 1
        elif candidate.completed == credited and candidate.monthly == monthly and candidate.whole == whole:
            rejected['no-improvement'] += 1
        else:
            report['protectedImprovements'] += 1
            score = (-sum(candidate.completed.values()), candidate.monthly, candidate.whole, candidate.span, edit.order)
            if best is None or score < best[0]:
                best = score, candidate, last_lot, edit
                report['winningEvaluation'] = report['graphEvaluations']
    report['rejected'] = dict(rejected)
    report['runtimeMs'] = _elapsed(started)
    if best is None:
        return dict(report, skipReason='no-protected-improvement' if report['graphEvaluations'] else 'no-eligible-edit')
    _, candidate, last_lot, edit = best
    original = {lot['key']: lot['complete'] for lot, _ in graph.lot_routes}
    _apply_edit(graph, edit)
    moves = graph.apply(candidate)
    changes = {'newMonthLots': [], 'lostMonthLots': []}
    for lot, _ in graph.lot_routes:
        before, after = original[lot['key']], lot['complete']
        if (before < graph.cutoff) != (after < graph.cutoff):
            changes['newMonthLots' if after < graph.cutoff else 'lostMonthLots'].append(
                {'lotId': lot['id'], 'lotKey': lot['key'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                 'oldComplete': before, 'complete': after})
    report.update(applied=True, move=edit.detail, movedOperations=[move for move in moves if 'fromType' in move],
                  after=_metrics(candidate.completed, candidate.monthly, candidate.whole, last_lot, candidate.span),
                  deliveryGainsByPpn=dict(candidate.completed - credited), runtimeMs=_elapsed(started), **changes)
    return report


def _apply_edit(graph, edit):
    previous = Edit({idx: graph.chains[idx] for idx in edit.chains},
                    {key: graph.assigned[key] for key in edit.assignments}, {}, ())
    for idx, chain in edit.chains.items():
        graph.chains[idx] = chain
    for key, idx in edit.assignments.items():
        graph.assigned[key] = idx
    return previous
