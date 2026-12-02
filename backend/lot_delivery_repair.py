"""Try bounded repairs of late Lots on the incumbent operation graph."""
import math
import time
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from itertools import islice, zip_longest
from typing import NamedTuple

from cp_delivery import Edit, _apply_edit, _cp1_edits
from cp_exchange import _elapsed, _metrics
from cp_reassignment import DAY_MS, MINUTE_MS, ScheduleGraph, _wip_protection
from schedule_ranking import graph_rank, overall_mode

DEFAULT_BUDGET = 288
MAX_WORK = 4_000_000
MAX_POSITIONS = 30_000
MAX_TARGETS = 12
NEAR_DEADLINE_MS = 2 * 60 * MINUTE_MS


class Slot(NamedTuple):
    op: int
    destination: int
    neighbor: int
    swap: bool


class RepairSearch:
    def __init__(self, graph, reference, graph_budget, *, call_limit=None):
        self.graph, self.reference = graph, reference
        self.aggregate = overall_mode(graph.ctx.get('options', {}))
        self.reference_rank = graph_rank(graph, reference) if self.aggregate else None
        self.graph_budget = graph_budget
        self.call_limit = graph_budget if call_limit is None else call_limit
        self.baseline, self.monthly, self.whole, self.last = graph.original_score()
        self.resource_end = self.last_resource_end(reference)
        self.position_budget = min(MAX_POSITIONS, max(4_800, graph_budget * 120))
        self.routes = {lot['key']: route for lot, route in graph.lot_routes}
        self.lots = {lot['key']: lot for lot, _ in graph.lot_routes}
        self.suffix = {}
        self.previous = {}
        self.bake_inputs = defaultdict(set)
        for route in self.routes.values():
            total = 0
            for index in range(len(route) - 1, -1, -1):
                key = route[index]
                total += graph.operations[key].processing
                self.suffix[key] = total
                self.previous[key] = route[index - 1] if index else None
                if index and graph.operations[key].kind == 'bake':
                    self.bake_inputs[key].add(route[index - 1])
        self.report = {'graphEvaluations': 0, 'positionsChecked': 0, 'positionBudget': self.position_budget}
        self.rejected, self.evaluations = Counter(), Counter()
        self.best = None
        self.winners = {}
        self.switch_only = 0
        self.graph_seconds = 0

    def can_run(self, key, resource):
        graph = self.graph
        machine = graph.machines[resource]
        op = graph.operations[key]
        lot = self.lots[op.task['lotKey']]
        return (resource not in graph.locked_cp and machine['available'] and
                machine['type'] in lot['allowedTypes'] and (machine['id'], op.state[0]) not in graph.banned and
                bool(op.state[0] and op.state[1]) and graph.card_allowed(op.state[1], resource))

    def wait(self, key, plan):
        previous = self.previous[key]
        ready = plan.end[previous] if previous is not None else self.graph.release[key]
        return max(0, plan.begin[key] - ready)

    def last_resource_end(self, plan):
        return max((end + op.cooldown for end, op in zip(plan.end, self.graph.operations) if op.kind != 'qtime'),
                   default=self.graph.start)

    def placements(self, key, plan, clocks, *, follow=False):
        graph = self.graph
        op = graph.operations[key]
        source = graph.assigned[key]
        if not self.can_run(key, source):
            return {}
        route_prev = self.previous[key]
        ready = plan.end[route_prev] if route_prev is not None else graph.release[key]
        chain = graph.chains[source]
        index = chain.index(key)
        remainder = chain[:index] + chain[index + 1:]
        removal = graph.insertion_cost(remainder, index, key, source)
        route = self.routes[op.task['lotKey']]
        latest = graph.cutoff - self.suffix[key] + op.processing
        grace = NEAR_DEADLINE_MS if not follow and self.suffix[key] - op.processing <= 4 * NEAR_DEADLINE_MS else 0
        preferred = min(latest, max(ready + op.processing, graph.cutoff - (plan.end[route[-1]] - plan.end[key])))
        if ready + op.processing >= latest + grace or (not follow and (self.wait(key, plan) < 30 * MINUTE_MS or
                plan.end[key] < preferred and key != route[-1])):
            return {}
        choices = defaultdict(list)
        lower = max(ready - DAY_MS, preferred - 3 * DAY_MS)
        upper = min(plan.end[key] + (4 * 60 * MINUTE_MS if follow else 0), latest - op.processing + DAY_MS / 2)
        for destination, machine in enumerate(graph.machines):
            if self.report['positionsChecked'] >= self.position_budget:
                break
            if not self.can_run(key, destination):
                continue
            line = remainder if source == destination else graph.chains[destination]
            clock = clocks[destination]
            if source == destination:
                clock = clock[:index] + clock[index + 1:]
            first = max(0, bisect_left(clock, lower) - 1)
            last = bisect_right(clock, upper) if clock else 0
            for pos in range(first, last + 1):
                if self.report['positionsChecked'] >= self.position_budget:
                    break
                self.report['positionsChecked'] += 1
                neighbor = line[pos] if pos < len(line) else -1
                at = plan.begin[neighbor] if neighbor >= 0 else max(ready, plan.end[line[-1]] if line else graph.start)
                prior = line[pos - 1] if pos else None
                peer = graph.operations[neighbor] if neighbor >= 0 else None
                anchor = graph.cp_anchors.get(destination)
                previous_state = (graph.operations[prior].state if prior is not None else anchor[1] if anchor else
                                  (machine['initialRecipe'], machine['initialCard']))
                free = plan.end[prior] if prior is not None else anchor[0] if anchor else graph.start
                empty = not pos and not anchor and graph.initial_empty[machine['id']]
                _, recipe, card = graph.setup(previous_state, op.state, empty)
                duration = op.processing + recipe + card
                estimated = graph.gap(machine['_blocks'], max(ready, free), duration, True) + duration
                if estimated >= latest + grace or (not follow and estimated >= plan.end[key] - 30 * MINUTE_MS):
                    continue
                if follow and estimated > max(plan.end[key] + 60 * MINUTE_MS, preferred):
                    continue
                proximity = (max(0, estimated - preferred), abs(estimated - preferred))
                match = op.state == previous_state or (peer and op.state == peer.state)
                if destination == source and pos == index:
                    continue
                is_bridge = estimated >= latest
                gain = removal - graph.insertion_cost(line, pos, key, destination)
                slot = Slot(key, destination, neighbor, False)
                if match or not line or destination == source or estimated <= at:
                    group = 'near-deadline' if is_bridge else 'insert'
                    choices[group].append(((-gain, *proximity), slot))
                elif not is_bridge and gain >= 0:
                    # A setup-neutral insertion can reflow the queue even if the old gap does not fit it.
                    choices['queue-reflow'].append(((estimated - at, *proximity), slot))
                if peer and peer.state == op.state and self.can_run(neighbor, source):
                    # Swapping equal states preserves the two resource state sequences.
                    peer_prev = self.previous[neighbor]
                    peer_ready = plan.end[peer_prev] if peer_prev is not None else graph.release[neighbor]
                    source_free = plan.end[chain[index - 1]] if index else graph.cp_anchors.get(source, (graph.start,))[0]
                    peer_route = self.routes[peer.task['lotKey']]
                    risk = (plan.end[peer_route[-1]] < graph.cutoff and
                            max(source_free, peer_ready) + self.suffix[neighbor] >= graph.cutoff)
                    group = 'near-deadline' if is_bridge else 'swap'
                    choices[group].append(((int(risk), *proximity), Slot(key, destination, neighbor, True)))
        return {kind: sorted(family) for kind, family in choices.items()}

    def slot_groups(self, operations, plan, *, follow=False):
        clocks = [[plan.begin[key] for key in chain] for chain in self.graph.chains[:len(self.graph.machines)]]
        proposals = [self.placements(key, plan, clocks, follow=follow) for key in operations]
        for kinds in (('insert', 'swap'), ('near-deadline',), ('queue-reflow',)):
            families = [options[kind] for options in proposals for kind in kinds if kind in options]
            yield (slot for rank in zip_longest(*families) for _, slot in sorted(pair for pair in rank if pair is not None))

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

    def trial(self, edit, kind):
        graph = self.graph
        prior = _apply_edit(graph, edit)
        started = time.perf_counter()
        try:
            return graph.calculate()
        finally:
            self.graph_seconds += time.perf_counter() - started
            self.evaluations[kind] += 1
            self.report['graphEvaluations'] += 1
            _apply_edit(graph, prior)

    def assess(self, result):
        if result is None:
            reason = 'explicit-card-type' if self.graph.card_type_conflict else 'cycle-or-frozen-resource'
            return None, None, None, [reason]
        lost = self.baseline - result.completed
        actual_last = max(result.end[r[-1]] for r in self.routes.values())
        delivery = sum(result.completed.values()) - sum(self.baseline.values())
        failures = []
        if self.aggregate:
            return lost, actual_last, delivery, failures
        if lost:
            failures.append('product-delivery')
        if result.monthly > self.monthly or result.whole > self.whole:
            failures.append('changeovers')
        if result.span > self.reference.span or actual_last > self.last or self.last_resource_end(result) > self.resource_end:
            failures.append('end-boundary')
        return lost, actual_last, delivery, failures

    def improves(self, result):
        return self.aggregate and graph_rank(self.graph, result) > self.reference_rank

    def register(self, result, combined, root, actual_last, delivery):
        score = (-delivery, result.monthly, result.whole, actual_last, result.span, len(combined))
        winner = (score, result, combined, actual_last, root)
        if self.best is None or score < self.best[0]:
            self.best = winner
        if root not in self.winners or score < self.winners[root][0]:
            self.winners[root] = winner

    def evaluate(self, edit, kind, root, prefix=None):
        graph = self.graph
        result = self.trial(edit, kind)
        lost, actual_last, delivery, failures = self.assess(result)
        self.rejected.update(failures)
        if result is None:
            return None
        if not failures:
            if self.improves(result) or (not self.aggregate and delivery > 0):
                self.register(result, (prefix or []) + [edit], root, actual_last, delivery)
            elif result.monthly < self.monthly or result.whole < self.whole:
                self.switch_only += 1
        finish = result.end[self.routes[root][-1]]
        if (not prefix and (failures or finish >= graph.cutoff) and
                finish < self.reference.end[self.routes[root][-1]]):
            # Keep advancing partials even if they displace protected work. Only the terminal graph is eligible.
            return (result, edit, root, lost, actual_last, delivery)
        return None

    def priority(self, partial):
        plan, _, root, lost, end, gain = partial
        late = max(0, plan.end[self.routes[root][-1]] - self.graph.cutoff + 1)
        if self.aggregate:
            return (-gain, plan.monthly, plan.whole, late, end)
        return (bool(late), sum(lost.values()), max(0, plan.whole-self.whole) + max(0, plan.monthly-self.monthly),
                late, max(0, end-self.last), -gain)

    def followups(self, plan, root, edited):
        graph = self.graph
        victims = [key for key, route in self.routes.items()
                   if plan.end[route[-1]] >= graph.cutoff > self.reference.end[route[-1]]]
        victims.sort(key=lambda key: (plan.end[self.routes[key][-1]], -self.lots[key]['wafer'], key))
        for key in [*victims[:2], root]:
            route = self.routes[key]
            cp = [op for op in route if graph.operations[op].kind == 'cp' and op not in edited]
            cp.sort(key=lambda op: (-max(0, self.wait(op, plan) - self.wait(op, self.reference)),
                                    -self.wait(op, plan), -route.index(op)))
            normal, _, reflow = self.slot_groups(cp[:3], plan, follow=True)
            if key != root:
                yield from islice(normal, 4)
                yield from islice(reflow, 2)
            else:
                yield from islice(normal, 12)
                yield from islice(reflow, 2)

    def batch_blockers(self, route):
        plan = self.reference
        for previous, key in zip(route, route[1:]):
            if key not in self.bake_inputs:
                continue
            for peer in sorted(self.bake_inputs[key] - {previous}):
                if (plan.end[peer] == plan.begin[key] and plan.end[peer] > plan.end[previous] and
                        self.graph.operations[peer].kind == 'cp'):
                    yield peer

    def combine_winners(self):
        graph = self.graph
        winners = sorted(self.winners.values(), key=lambda row: row[0])[:4]
        for index, (_, _, first, _, root) in enumerate(winners):
            first_resources = {resource for edit in first for resource in edit.chains}
            for _, _, second, _, _ in winners[index + 1:]:
                if self.report['graphEvaluations'] >= self.call_limit:
                    return
                if first_resources.intersection(resource for edit in second for resource in edit.chains):
                    continue
                edits = first + second
                undo = [_apply_edit(graph, edit) for edit in edits[:-1]]
                try:
                    self.evaluate(edits[-1], 'combined', root, edits[:-1])
                finally:
                    for edit in reversed(undo):
                        _apply_edit(graph, edit)

    def run(self):
        graph, reference = self.graph, self.reference
        late = [key for key, route in self.routes.items() if reference.end[route[-1]] >= graph.cutoff and
                graph.release[route[0]] + self.suffix[route[0]] < graph.cutoff]
        late.sort(key=lambda key: (reference.end[self.routes[key][-1]], -self.lots[key]['wafer'], key))
        targets = late[:MAX_TARGETS]
        self.report.update(lateTargets=len(late), selectedTargets=len(targets))
        if not targets or not self.graph_budget:
            return
        per_target = max(1, min(14, (self.graph_budget * 2 // 3) // len(targets)))
        catalog = defaultdict(list)
        catalog_report = {}
        for edit in _cp1_edits(graph, catalog_report):
            key = edit.detail['lotKey']
            if key in targets and len(catalog[key]) < 2:
                catalog[key].append(edit)
        self.report['cp1CatalogPositionsChecked'] = catalog_report['positionsChecked']
        self.report['cp1CatalogPositionBudget'] = catalog_report['positionBudget']
        beam = []
        bridges = []
        for rank, root in enumerate(targets):
            route = self.routes[root]
            cp = [key for key in route if graph.operations[key].kind == 'cp']
            cp.extend(islice(self.batch_blockers(route), 2))
            normal, bridge, reflow = self.slot_groups(cp, reference)
            ordinary = list(islice(normal, per_target))
            reflow_limit = 10 if rank == 0 else 4 if rank < 3 else 1
            additional = list(islice(bridge, 2)) + list(islice(reflow, reflow_limit))
            choices = [self.edit(slot) for slot in ordinary + additional]
            choices.extend(edit._replace(detail=dict(edit.detail, step='CP1')) for edit in catalog[root])
            candidates = []
            for edit in choices:
                if self.report['graphEvaluations'] >= self.call_limit:
                    break
                kind = ('bake-teammate' if edit.detail['lotKey'] != root else
                        'cp1' if edit.detail.get('step', 'CP1') == 'CP1' else 'downstream')
                partial = self.evaluate(edit, kind, root)
                if partial is not None:
                    candidates.append(partial)
            ordered = sorted(candidates, key=self.priority)
            beam.extend(ordered[:2])
            bridges.extend(islice((partial for partial in ordered if self.is_deadline_bridge(partial)), 1))

        closest = sorted(bridges, key=self.priority)[:2]
        remaining = sorted((partial for partial in beam if all(partial is not option for option in closest)),
                           key=self.priority)[:5 - len(closest)]
        for plan, prefix, root, _, _, _ in closest + remaining:
            if self.report['graphEvaluations'] >= self.graph_budget - 6:
                break
            original = _apply_edit(graph, prefix)
            try:
                for slot in islice(self.followups(plan, root, prefix.assignments), 14):
                    if self.report['graphEvaluations'] >= self.graph_budget - 6:
                        break
                    self.evaluate(self.edit(slot), 'joint', root, [prefix])
            finally:
                _apply_edit(graph, original)
        self.combine_winners()

    def is_deadline_bridge(self, partial):
        plan, _, root, lost, end, _ = partial
        if self.aggregate:
            return self.graph.cutoff <= plan.end[self.routes[root][-1]] < self.graph.cutoff + NEAR_DEADLINE_MS
        return (not lost and self.graph.cutoff <= plan.end[self.routes[root][-1]] < self.graph.cutoff + NEAR_DEADLINE_MS
                and plan.monthly <= self.monthly and plan.whole <= self.whole and end <= self.last
                and plan.span <= self.reference.span and self.last_resource_end(plan) <= self.resource_end)


def repair_lot_delivery(ctx, gap, *, budget=DEFAULT_BUDGET, continue_route=True, suffix_card=False,
                        calibration_in_budget=False):
    started = time.perf_counter()
    report = {'applied': False, 'graphEvaluations': 0, 'calibrationEvaluations': 0, 'extraFullDecodes': 0}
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
    calibration_started = time.perf_counter()
    reference = graph.calculate()
    report.update(calibrationEvaluations=1, calibrationMs=_elapsed(calibration_started),
                  before=_metrics(credited, monthly, whole, last, occupied))
    report['before']['lastResourceEnd'] = max((op.task['end'] for op in graph.operations if op.kind != 'qtime'),
                                              default=graph.start)
    report['after'] = dict(report['before'])
    if (reference is None or (reference.completed, reference.monthly, reference.whole, reference.span) !=
            (credited, monthly, whole, occupied) or max(reference.end[route[-1]] for _, route in graph.lot_routes) != last):
        return dict(report, skipReason='reference-graph-mismatch', runtimeMs=_elapsed(started))
    cap = min(budget, MAX_WORK // len(graph.operations))
    call_limit = min(cap, budget - 1) if calibration_in_budget else cap
    if call_limit <= 0:
        return dict(report, skipReason='graph-budget-exhausted', runtimeMs=_elapsed(started))
    search = RepairSearch(graph, reference, cap, call_limit=call_limit)
    search_started = time.perf_counter()
    search.run()
    can_try_delivery = search.best is None or (search.aggregate and search.best[0][0] >= 0)
    if continue_route and can_try_delivery:
        from late_route_repair import LateRouteRepair

        search.report['routeContinuation'] = LateRouteRepair(search).run()
    suffix = None
    if suffix_card and (search.best is None or (search.aggregate and search.best[0][0] >= 0)):
        from suffix_card_repair import SuffixCardRepair

        suffix, search.report['suffixCardRepair'] = SuffixCardRepair(search).run()
        if suffix is not None and search.aggregate and search.best is not None:
            if graph_rank(graph, suffix.plan) <= graph_rank(graph, search.best[1]):
                suffix = None
    report.update(search.report, evaluationBudget=cap, graphEvaluationsByPhase=dict(search.evaluations),
                  rejected=dict(search.rejected), protectedSwitchOnly=search.switch_only,
                  graphEvaluationMs=round(1000 * search.graph_seconds, 2),
                  candidateGenerationAndScoringMs=max(0, round(_elapsed(search_started) - 1000 * search.graph_seconds, 2)))
    if search.best is None and suffix is None:
        return dict(report, skipReason='no-protected-delivery-gain', runtimeMs=_elapsed(started))
    if suffix is None:
        _, winner, moves, new_last, root = search.best
        for edit in moves:
            _apply_edit(graph, edit)
        adjustments = [edit.detail for edit in moves]
    else:
        root, winner, edit, card, adjustments = suffix
        _apply_edit(graph, edit)
        for key in card.nodes:
            op = graph.operations[key]
            op.task['card'] = card.card
            graph.operations[key] = op._replace(state=(op.state[0], card.card))
        new_last = max(winner.end[route[-1]] for _, route in graph.lot_routes)
        report['solutionStage'] = 'lot-suffix-card-repair'
    old = {lot['key']: lot['complete'] for lot, _ in graph.lot_routes}
    graph.apply(winner)
    entered, exited = [], []
    for lot, _ in graph.lot_routes:
        before, after = old[lot['key']], lot['complete']
        if (before < graph.cutoff) != (after < graph.cutoff):
            group = entered if after < graph.cutoff else exited
            group.append({'lotKey': lot['key'], 'lotId': lot['id'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                          'oldComplete': before, 'complete': after})
    report.update(applied=True, move={'lotId': search.lots[root]['id'], 'adjustments': adjustments},
                  newMonthLots=entered, lostMonthLots=exited, deliveryGainsByPpn=dict(winner.completed - credited),
                  after=_metrics(winner.completed, winner.monthly, winner.whole, new_last, winner.span),
                  runtimeMs=_elapsed(started))
    report['after']['lastResourceEnd'] = search.last_resource_end(winner)
    return report
