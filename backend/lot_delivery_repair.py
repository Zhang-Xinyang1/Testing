"""Try bounded repairs of late Lots on the incumbent operation graph."""
import math
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from itertools import islice, zip_longest
from typing import NamedTuple

from cp_delivery import Edit, _apply_edit, _cp1_edits
from cp_exchange import _elapsed, _metrics
from cp_reassignment import DAY_MS, MINUTE_MS, ScheduleGraph, _wip_protection

DEFAULT_BUDGET = 960
MAX_WORK = 4_000_000
MAX_POSITIONS = 72_000
MAX_TARGETS = 20


class Slot(NamedTuple):
    op: int
    destination: int
    neighbor: int
    swap: bool


class RepairSearch:
    def __init__(self, graph, reference, graph_budget):
        self.graph, self.reference = graph, reference
        self.graph_budget = graph_budget
        self.baseline, self.monthly, self.whole, self.last = graph.original_score()
        self.position_budget = min(MAX_POSITIONS, max(4_800, graph_budget * 120))
        self.routes = {lot['key']: route for lot, route in graph.lot_routes}
        self.lots = {lot['key']: lot for lot, _ in graph.lot_routes}
        self.suffix = {}
        self.previous = {}
        for route in self.routes.values():
            total = 0
            for index in range(len(route) - 1, -1, -1):
                key = route[index]
                total += graph.operations[key].processing
                self.suffix[key] = total
                self.previous[key] = route[index - 1] if index else None
        self.report = {'graphEvaluations': 0, 'positionsChecked': 0, 'positionBudget': self.position_budget}
        self.rejected, self.evaluations = Counter(), Counter()
        self.best = None
        self.switch_only = 0

    def can_run(self, key, resource):
        graph = self.graph
        machine = graph.machines[resource]
        op = graph.operations[key]
        lot = self.lots[op.task['lotKey']]
        return (resource not in graph.locked_cp and machine['available'] and
                machine['type'] in lot['allowedTypes'] and (machine['id'], op.state[0]) not in graph.banned and
                bool(op.state[0] and op.state[1]))

    def wait(self, key, plan):
        previous = self.previous[key]
        ready = plan.end[previous] if previous is not None else self.graph.release[key]
        return max(0, plan.begin[key] - ready)

    def placements(self, key, plan, due, original_limit):
        graph = self.graph
        op = graph.operations[key]
        source = graph.assigned[key]
        if not self.can_run(key, source):
            return []
        route_prev = self.previous[key]
        ready = plan.end[route_prev] if route_prev is not None else graph.release[key]
        chain = graph.chains[source]
        index = chain.index(key)
        remainder = chain[:index] + chain[index + 1:]
        removal = graph.insertion_cost(remainder, index, key, source)
        choices = []
        cursor = plan.begin[key]
        lower = max(graph.start, ready - 2 * DAY_MS, due - 6 * DAY_MS)
        upper = min(original_limit, max(due, cursor) + DAY_MS)
        for destination, machine in enumerate(graph.machines):
            if not self.can_run(key, destination):
                continue
            line = remainder if source == destination else graph.chains[destination]
            clock = [plan.begin[neighbor] for neighbor in line]
            for pos in range(bisect_left(clock, lower), len(line) + 1):
                if self.report['positionsChecked'] >= self.position_budget:
                    return sorted(choices)
                self.report['positionsChecked'] += 1
                neighbor = line[pos] if pos < len(line) else -1
                at = plan.begin[neighbor] if neighbor >= 0 else max(ready, plan.end[line[-1]] if line else graph.start)
                if at > upper:
                    break
                prior = line[pos - 1] if pos else None
                peer = graph.operations[neighbor] if neighbor >= 0 else None
                anchor = graph.cp_anchors.get(destination)
                previous_state = (graph.operations[prior].state if prior is not None else anchor[1] if anchor else
                                  (machine['initialRecipe'], machine['initialCard']))
                free = plan.end[prior] if prior is not None else anchor[0] if anchor else graph.start
                empty = not pos and not anchor and graph.initial_empty[machine['id']]
                _, recipe, card = graph.setup(previous_state, op.state, empty)
                duration = op.processing + recipe + card
                estimated = graph.gap(machine['_blocks'], max(ready, free), duration, True)
                penalty = abs(estimated - due) + 3 * max(0, ready - at) + 4 * max(0, estimated - due)
                if peer and peer.state == op.state and self.can_run(neighbor, source):
                    # Replacing like with like preserves the two resource state sequences.
                    choices.append((penalty, Slot(key, destination, neighbor, True)))
                match = op.state == previous_state or (peer and op.state == peer.state)
                fits_gap = estimated + duration <= (at if peer else self.reference.span)
                if not (match or fits_gap or destination == source):
                    continue
                if destination == source and pos == index:
                    continue
                gain = removal - graph.insertion_cost(line, pos, key, destination)
                if gain < -1:
                    continue
                choices.append((penalty + (0 if fits_gap else 45 * MINUTE_MS) - gain * 90 * MINUTE_MS,
                                Slot(key, destination, neighbor, False)))
        return sorted(choices)

    def edit(self, slot):
        graph = self.graph
        source = graph.assigned[slot.op]
        left = graph.chains[source][:]
        right = left if source == slot.destination else graph.chains[slot.destination][:]
        assignments = {slot.op: slot.destination}
        if slot.swap:
            a, b = left.index(slot.op), right.index(slot.neighbor)
            left[a], right[b] = slot.neighbor, slot.op
            assignments[slot.neighbor] = source
        else:
            left.remove(slot.op)
            if slot.neighbor >= 0:
                right.insert(right.index(slot.neighbor), slot.op)
            else:
                right.append(slot.op)
        task = graph.operations[slot.op].task
        peer = graph.operations[slot.neighbor].task if slot.neighbor >= 0 else {}
        action = 'swap' if slot.swap else 'insert-before' if slot.neighbor >= 0 else 'append'
        detail = {'action': action, 'lotId': task['lotId'],
                  'step': task['step'], 'opIndex': task['opIndex'], 'lotKey': task['lotKey'],
                  'fromMachine': graph.machines[source]['id'], 'toMachine': graph.machines[slot.destination]['id'],
                  'neighborLotId': peer.get('lotId'), 'neighborStep': peer.get('step')}
        return Edit({source: left, slot.destination: right}, assignments, detail, tuple(slot))

    def evaluate(self, edit, kind, root, prefix=None):
        graph = self.graph
        prior = _apply_edit(graph, edit)
        result = graph.calculate()
        _apply_edit(graph, prior)
        self.evaluations[kind] += 1
        self.report['graphEvaluations'] += 1
        if result is None:
            self.rejected['cycle-or-frozen-resource'] += 1
            return None
        lost = self.baseline - result.completed
        actual_last = max(result.end[r[-1]] for r in self.routes.values())
        delivery = sum(result.completed.values()) - sum(self.baseline.values())
        failures = []
        if lost:
            failures.append('product-delivery')
        if result.monthly > self.monthly or result.whole > self.whole:
            failures.append('changeovers')
        if result.span > self.reference.span or actual_last > self.last:
            failures.append('end-boundary')
        self.rejected.update(failures)
        combined = [prefix, edit] if prefix is not None else [edit]
        if not failures:
            if delivery > 0:
                score = (-delivery, result.monthly, result.whole, actual_last, result.span, len(combined))
                if self.best is None or score < self.best[0]:
                    self.best = (score, result, combined, actual_last, root)
            elif result.monthly < self.monthly or result.whole < self.whole:
                self.switch_only += 1
        if prefix is None and (result.end[self.routes[root][-1]] < self.reference.end[self.routes[root][-1]]):
            # Keep advancing partials even if they displace protected work. Only the terminal graph is eligible.
            return (result, edit, root, lost, actual_last, delivery)
        return None

    def priority(self, partial):
        plan, _, root, lost, end, gain = partial
        late = max(0, plan.end[self.routes[root][-1]] - self.graph.cutoff + 1)
        return (bool(late), sum(lost.values()), max(0, plan.whole-self.whole) + max(0, plan.monthly-self.monthly),
                late, max(0, end-self.last), -gain)

    def followups(self, plan, root):
        graph = self.graph
        victims = [key for key, route in self.routes.items()
                   if plan.end[route[-1]] >= graph.cutoff > self.reference.end[route[-1]]]
        victims.sort(key=lambda key: (plan.end[self.routes[key][-1]], -self.lots[key]['wafer'], key))
        offered = []
        for key in [*victims[:2], root]:
            route = self.routes[key]
            cp = [op for op in route if graph.operations[op].kind == 'cp']
            cp.sort(key=lambda op: (-max(0, self.wait(op, plan) - self.wait(op, self.reference)),
                                    -self.wait(op, plan), -route.index(op)))
            for operation in cp[:3]:
                due = min(graph.cutoff - self.suffix[operation], plan.begin[operation] -
                          max(0, plan.end[route[-1]] - graph.cutoff + 1))
                upper = max(self.reference.begin[operation], plan.begin[operation]) + DAY_MS
                offered.append([slot for _, slot in self.placements(operation, plan, due, upper)[:8]])
        yield from (slot for group in zip_longest(*offered) for slot in group if slot is not None)

    def run(self):
        graph, reference = self.graph, self.reference
        late = [key for key, route in self.routes.items() if reference.end[route[-1]] >= graph.cutoff and
                graph.release[route[0]] + self.suffix[route[0]] < graph.cutoff]
        late.sort(key=lambda key: (reference.end[self.routes[key][-1]], -self.lots[key]['wafer'], key))
        targets = late[:MAX_TARGETS]
        self.report.update(lateTargets=len(late), selectedTargets=len(targets))
        if not targets or not self.graph_budget:
            return
        per_target = max(1, min(36, (self.graph_budget * 3 // 5) // len(targets)))
        catalog = defaultdict(list)
        for edit in _cp1_edits(graph, {}):
            key = edit.detail['lotKey']
            if key in targets and len(catalog[key]) < 4:
                catalog[key].append(edit)
        beam = []
        for root in targets:
            route = self.routes[root]
            offers = []
            for key in route:
                if graph.operations[key].kind != 'cp':
                    continue
                due = min(graph.cutoff - self.suffix[key], reference.begin[key] -
                          max(0, reference.end[route[-1]] - graph.cutoff + 1))
                offers.append([slot for _, slot in self.placements(key, reference, due, reference.begin[key])[:12]])
            primary = (self.edit(slot) for row in zip_longest(*offers) for slot in row if slot is not None)
            choices = [*catalog[root], *islice(primary, max(0, per_target-len(catalog[root])))]
            candidates = []
            for edit in choices:
                if self.report['graphEvaluations'] >= self.graph_budget:
                    break
                partial = self.evaluate(edit, 'cp1' if edit.detail.get('step', 'CP1') == 'CP1' else 'downstream', root)
                if partial is not None:
                    candidates.append(partial)
            beam.extend(sorted(candidates, key=self.priority)[:3])

        for plan, prefix, root, _, _, _ in sorted(beam, key=self.priority):
            if self.report['graphEvaluations'] >= self.graph_budget:
                break
            original = _apply_edit(graph, prefix)
            for slot in islice(self.followups(plan, root), 24):
                if self.report['graphEvaluations'] >= self.graph_budget:
                    break
                self.evaluate(self.edit(slot), 'joint', root, prefix)
            _apply_edit(graph, original)


def repair_lot_delivery(ctx, gap, *, budget=DEFAULT_BUDGET):
    started = time.perf_counter()
    report = {'applied': False, 'graphEvaluations': 0, 'calibrationEvaluations': 0}
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route', runtimeMs=_elapsed(started))
    if not any(lot['complete'] >= ctx['monthEnd'] for lot in ctx['lots']):
        return dict(report, skipReason='no-late-lots', runtimeMs=_elapsed(started))
    locked, anchors, wip = _wip_protection(ctx)
    if wip['unsupported']:
        return dict(report, skipReason='unresolved-wip', wipProtection=wip, runtimeMs=_elapsed(started))
    if ctx['wip']:
        report['wipProtection'] = wip
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    credited, monthly, whole, last = graph.original_score()
    occupied = max([last] + [op.task['end'] for op in graph.operations])
    reference = graph.calculate()
    report.update(calibrationEvaluations=1, before=_metrics(credited, monthly, whole, last, occupied))
    report['after'] = dict(report['before'])
    if (reference is None or (reference.completed, reference.monthly, reference.whole, reference.span) !=
            (credited, monthly, whole, occupied) or max(reference.end[route[-1]] for _, route in graph.lot_routes) != last):
        return dict(report, skipReason='reference-graph-mismatch', runtimeMs=_elapsed(started))
    cap = min(budget, MAX_WORK // len(graph.operations))
    search = RepairSearch(graph, reference, cap)
    search.run()
    report.update(search.report, evaluationBudget=cap, graphEvaluationsByPhase=dict(search.evaluations),
                  rejected=dict(search.rejected), protectedSwitchOnly=search.switch_only)
    if search.best is None:
        return dict(report, skipReason='no-protected-delivery-gain', runtimeMs=_elapsed(started))
    _, winner, moves, new_last, root = search.best
    for edit in moves:
        _apply_edit(graph, edit)
    old = {lot['key']: lot['complete'] for lot, _ in graph.lot_routes}
    graph.apply(winner)
    entered, exited = [], []
    for lot, _ in graph.lot_routes:
        before, after = old[lot['key']], lot['complete']
        if (before < graph.cutoff) != (after < graph.cutoff):
            group = entered if after < graph.cutoff else exited
            group.append({'lotKey': lot['key'], 'lotId': lot['id'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                          'oldComplete': before, 'complete': after})
    report.update(applied=True, move={'lotId': search.lots[root]['id'], 'adjustments': [edit.detail for edit in moves]},
                  newMonthLots=entered, lostMonthLots=exited, deliveryGainsByPpn=dict(winner.completed - credited),
                  after=_metrics(winner.completed, winner.monthly, winner.whole, new_last, winner.span),
                  runtimeMs=_elapsed(started))
    return report
