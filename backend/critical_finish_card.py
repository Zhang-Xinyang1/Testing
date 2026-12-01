"""Choose near-deadline CP pairs that can retain the actual successor's card."""

from cp_delivery import Edit
from cp_reassignment import MINUTE_MS
from suffix_card_repair import successor_card_savings

MAX_TARGETS = 24


def critical_card_candidates(search, counts):
    g, ref = search.graph, search.reference
    cutoff = g.cutoff
    late = sorted(((lot, route) for lot, route in g.lot_routes if ref.end[route[-1]] >= cutoff),
                  key=lambda item: (ref.end[item[1][-1]], -item[0]['wafer'], item[0]['key']))
    following = {left: right for chain in g.chains[:len(g.machines)] for left, right in zip(chain, chain[1:])}
    counts['lateLots'] = len(late)
    for lot, route in late[:MAX_TARGETS]:
        counts['targetsChecked'] += 1
        # The final resource operations must be two CP operations. Consecutive QTIMEs are retained.
        physical = [key for key in route if g.operations[key].kind != 'qtime']
        if len(physical) < 2:
            continue
        first, second = physical[-2:]
        op, successor = g.operations[first], g.operations[second]
        if op.kind != 'cp' or successor.kind != 'cp' or following.get(first) != second:
            continue
        counts['actualSuccessorPairsChecked'] += 1
        resource = g.assigned[first]
        if not search.can_run(first, resource) or not search.can_run(second, resource):
            continue
        prior, _, _, _ = ref.prep[first]
        empty = (first == g.chains[resource][0] and resource not in g.cp_anchors and
                 g.initial_empty[g.machines[resource]['id']])
        savings = successor_card_savings(g, resource, prior, op.state, successor.state, empty)
        if savings is None:
            continue
        entrance, outgoing = savings
        finish = ref.end[route[-1]]
        if finish - entrance - outgoing >= cutoff:
            counts['insufficientPreparationSavings'] += 1
            continue
        counts['proposedPairs'] += 1
        detail = {'successorStep': successor.task['step'], 'lateByMinutes': (finish-cutoff)/MINUTE_MS,
                  'reckonedFinishWithSavings': finish-entrance-outgoing}
        edit = Edit({}, {}, detail, (first, successor.state[1], second, entrance, outgoing))
        split = route.index(first)
        yield edit, lot, route[:split], route[split:], (), finish-entrance-outgoing
