"""Bounded suffix reflow, one delayed neighbour, and one legal card run."""
from __future__ import annotations

from collections import Counter
from itertools import groupby
from math import inf
from typing import NamedTuple

from cp_delivery import Edit, _apply_edit
from cp_reassignment import DAY_MS, MINUTE_MS
from schedule_ranking import graph_rank

MAX_BOUND_POSITIONS = 120_000
MAX_ROUTE_POSITIONS = 30_000
ROUTE_WIDTH = 48
NEIGHBOR_SLOTS = 6


def successor_card_savings(graph, resource, prior, old, following, empty):
    """Return entry and outgoing savings for a card legal on both recipes and this CP."""
    card = following[1]
    cards = graph.ctx.get('recipeCards', {})
    if (old[1] == card or not graph.card_allowed(card, resource) or
            card not in cards.get(old[0], ()) or card not in cards.get(following[0], ())):
        return None
    updated = (old[0], card)
    entry = sum(graph.setup(prior, old, empty)[1:]) - sum(graph.setup(prior, updated, empty)[1:])
    exit = sum(graph.setup(old, following)[1:]) - sum(graph.setup(updated, following)[1:])
    return (entry, exit) if entry >= 0 and exit > 0 else None


class Placement(NamedTuple):
    node: int
    resource: int | None
    begin: float
    start: float
    end: float


class CardRun(NamedTuple):
    resource: int
    nodes: tuple
    following: int
    card: str
    entrance: float
    saving: float


class SuffixSelection(NamedTuple):
    root: str
    plan: object
    edit: Edit
    card: CardRun
    adjustments: list


class SuffixCardRepair:
    def __init__(self, search):
        self.search, self.graph = search, search.graph
        g = self.graph
        self.reference = search.reference
        self.slots = [Placement(key, g.assigned[key], op.task.get('blockStart', op.task['start']), op.task['start'],
                                op.task['release'] if op.kind == 'bake' else op.task['end'])
                      for key, op in enumerate(g.operations)]
        self.original_chains = tuple(tuple(line) for line in g.chains)
        self.incoming = [[] for _ in g.operations]
        for left, right in sorted(g.edges):
            self.incoming[right].append(left)
        self.count = Counter()
        self.rejected = Counter()
        self.routing_only = None

    def ready(self, key, chosen):
        return max(self.graph.release[key], max((chosen.get(left, self.slots[left]).end for left in self.incoming[key]), default=0))

    def anchor(self, resource):
        g = self.graph
        machine = g.resources[resource]
        return g.cp_anchors.get(resource, (g.start, (machine.get('initialRecipe'), machine.get('initialCard'))))

    def singleton(self, key):
        op = self.graph.operations[key]
        return op.kind == 'bake' and len(op.task['lots']) == 1 and op.task['start'] >= self.graph.start

    def bake_gap(self, key, ready, chain, chosen=()):
        g = self.graph
        op = g.operations[key]
        resource = g.assigned[key]
        intervals = [*g.resources[resource]['_blocks'],
                     *((slot.begin, slot.end + g.operations[slot.node].cooldown) for slot in (*chain, *chosen))]
        self.count['bakeGapChecks'] += 1
        return g.gap(sorted(intervals, key=lambda span: span[0]), ready, op.processing + op.cooldown, True)

    def optimistic_end(self, root):
        """Prioritize a late route using fixed other processing and optimistic setup."""
        g = self.graph
        ready = g.start
        previous_states = set()
        for key in self.search.routes[root]:
            op = g.operations[key]
            ready = max(ready, g.release[key])
            if op.kind == 'qtime':
                ready += op.processing
            elif op.kind == 'bake' and self.singleton(key):
                resource = g.assigned[key]
                chain = [self.slots[node] for node in g.chains[resource] if node != key]
                ready = self.bake_gap(key, ready, chain) + op.processing
            elif op.kind == 'bake' or g.assigned[key] in g.locked_cp:
                fixed = self.slots[key]
                if ready > fixed.begin:
                    return inf
                ready = fixed.end
            else:
                earliest = inf
                for res, machine in enumerate(g.machines):
                    if not self.search.can_run(key, res):
                        continue
                    line = [self.slots[node] for node in g.chains[res] if g.operations[node].task['lotKey'] != root]
                    free, prior = self.anchor(res)
                    for index, following in enumerate((*line, None)):
                        if self.count['boundPositionsChecked'] >= MAX_BOUND_POSITIONS:
                            return inf
                        self.count['boundPositionsChecked'] += 1
                        at = max(ready, free)
                        if at + op.processing >= min(earliest, g.cutoff):
                            break
                        end_limit = following.start if following is not None else g.cutoff
                        if at + op.processing <= end_limit:
                            prep = min((sum(g.setup(state, op.state)[1:]) for state in previous_states | {prior}), default=0) if index else 0
                            end = g.gap(machine['_blocks'], at, prep + op.processing, True) + prep + op.processing
                            if end <= end_limit:
                                earliest = min(earliest, end)
                        if following is not None:
                            free, prior = following.end, g.operations[following.node].state
                ready = earliest
                previous_states.add(op.state)
            if ready >= g.cutoff:
                return inf
        return ready

    def cp_positions(self, key, ready, fixed, chosen, removed):
        g = self.graph
        op = g.operations[key]
        for res, machine in enumerate(g.machines):
            if not self.search.can_run(key, res):
                continue
            placed = [slot for slot in chosen.values() if slot.resource == res and slot.node in removed]
            line = sorted((*fixed[res], *placed), key=lambda item: item.start)
            free, prior = self.anchor(res)
            for index, following in enumerate((*line, None)):
                if self.count['routePositionsChecked'] >= MAX_ROUTE_POSITIONS:
                    return
                self.count['routePositionsChecked'] += 1
                at = max(ready, free)
                if at >= g.cutoff:
                    break
                empty = not index and res not in g.cp_anchors and g.initial_empty[machine['id']]
                prep = sum(g.setup(prior, op.state, empty)[1:])
                begin = g.gap(machine['_blocks'], at, prep + op.processing, True)
                end = begin + prep + op.processing
                # This is only a proposed order. The complete graph schedules the successor preparation.
                if end < g.cutoff and (following is None or end <= following.start):
                    yield Placement(key, res, begin, begin + prep, end)
                if following is not None:
                    free, prior = following.end, g.operations[following.node].state

    def routes(self, root):
        g = self.graph
        route = self.search.routes[root]
        removed = {key for key in route if self.singleton(key) or
                   (g.operations[key].kind == 'cp' and g.assigned[key] not in g.locked_cp)}
        fixed = [[self.slots[node] for node in line if node not in removed] for line in g.chains]
        states = [{}]
        for key in route:
            op, original = g.operations[key], self.slots[key]
            proposals = []
            for chosen in states:
                ready = self.ready(key, chosen)
                if op.kind == 'qtime':
                    options = [Placement(key, None, ready, ready, ready + op.processing)]
                elif key not in removed:
                    options = [original] if ready <= original.begin else []
                elif op.kind == 'cp':
                    options = self.cp_positions(key, ready, fixed, chosen, removed)
                else:
                    other = [p for p in chosen.values() if p.resource == original.resource and p.node in removed]
                    begin = self.bake_gap(key, ready, fixed[original.resource], other)
                    options = [Placement(key, original.resource, begin, begin, begin + op.processing)]
                proposals.extend({**chosen, key: slot} for slot in options if slot.end < g.cutoff)
            if not proposals:
                return []
            proposals.sort(key=lambda path: (path[key].end, sum(p.start-p.begin for p in path.values()),
                                             sum(self.slots[node].resource != p.resource for node,p in path.items())))
            unique = {}
            for path in proposals:
                unique.setdefault(tuple((p.resource, p.begin) for p in path.values()), path)
                if len(unique) == ROUTE_WIDTH:
                    break
            states = list(unique.values())
        return states

    def change_order(self, chosen):
        g = self.graph
        slots = [chosen.get(key, old) for key, old in enumerate(self.slots)]
        chains = [[] for _ in g.resources]
        assigned = {}
        for slot in slots:
            if slot.resource is not None:
                chains[slot.resource].append(slot.node)
            if slot.resource != g.assigned[slot.node]:
                assigned[slot.node] = slot.resource
        for line in chains:
            line.sort(key=lambda key: (slots[key].start, key))
        return Edit({res: line for res,line in enumerate(chains) if line != g.chains[res]}, assigned, {}, ())

    def late_victims(self, plan):
        cutoff = self.graph.cutoff
        return [key for key, lot in self.search.lots.items()
                if lot['complete'] < cutoff <= plan.end[self.search.routes[key][-1]]]

    def critical_successors(self):
        g, plan = self.graph, self.reference
        preceding = {right: left for line in g.chains for left,right in zip(line,line[1:])}
        node = max(range(len(g.operations)), key=lambda key: plan.end[key] + g.operations[key].cooldown)
        result = {}
        while node not in result:
            result[node] = len(result)
            candidates = [(plan.end[left], left) for left in self.incoming[node]]
            if node in preceding:
                left = preceding[node]
                candidates.append((plan.end[left] + g.operations[left].cooldown, left))
            if not candidates:
                break
            finish, left = max(candidates)
            if finish < plan.begin[node]:
                break
            node = left
        return result

    def card_edits(self, resource, targets):
        g = self.graph
        if resource in g.locked_cp or not g.machines[resource]['available']:
            return
        line = g.chains[resource]
        groups = [tuple(keys) for _,keys in groupby(line, key=lambda key: g.operations[key].state)]
        _, prior = self.anchor(resource)
        for index, (run, following) in enumerate(zip(groups, groups[1:])):
            self.count['cardBoundariesChecked'] += 1
            old = g.operations[run[0]].state
            new_state = g.operations[following[0]].state
            if following[0] in targets:
                empty = not index and resource not in g.cp_anchors and g.initial_empty[g.machines[resource]['id']]
                savings = successor_card_savings(g, resource, prior, old, new_state, empty)
                if savings is not None:
                    yield CardRun(resource, run, following[0], new_state[1], *savings)
            prior = old

    def neighbor_positions(self, key, plan):
        g = self.graph
        op = g.operations[key]
        source = g.assigned[key]
        ready = max(g.release[key], max((plan.end[p] for p in self.incoming[key]), default=0))
        proposals = []
        for res, machine in enumerate(g.machines):
            if not self.search.can_run(key, res):
                continue
            line = [node for node in g.chains[res] if node != key]
            old_index = g.chains[res].index(key) if res == source else -1
            free, state = self.anchor(res)
            for pos, next_key in enumerate((*line, None)):
                if self.count['neighborPositionsChecked'] >= MAX_ROUTE_POSITIONS:
                    break
                self.count['neighborPositionsChecked'] += 1
                at = max(ready, free)
                if at > plan.end[key] + DAY_MS:
                    break
                if pos != old_index:
                    empty = not pos and res not in g.cp_anchors and g.initial_empty[machine['id']]
                    prep = sum(g.setup(state, op.state, empty)[1:])
                    duration = op.processing + prep
                    end = g.gap(machine['_blocks'], at, duration, True) + duration
                    next_work = plan.span if next_key is None else plan.end[next_key]-g.operations[next_key].processing
                    outgoing = 0 if next_key is None else sum(g.setup(op.state, g.operations[next_key].state)[1:])
                    overrun = max(0, end-next_work+outgoing)
                    if not (prep and outgoing and overrun):
                        fitness = (max(0,end-plan.end[key]), overrun, prep+outgoing, abs(end-plan.end[key]), res, pos)
                        proposals.append((fitness, res, pos, line, next_key))
                if next_key is not None:
                    free, state = plan.end[next_key], g.operations[next_key].state
        for _, res, pos, line, next_key in sorted(proposals)[:NEIGHBOR_SLOTS]:
            changes = {source: [node for node in g.chains[source] if node != key], res: line[:pos]+[key]+line[pos:]}
            detail = self.cp_detail(key, res, next_key)
            yield Edit(changes, {key: res}, detail, (key,res,pos))

    def cp_detail(self, key, resource, next_key=None):
        g = self.graph
        task = g.operations[key].task
        return {'action': 'suffix-place', 'lotId': task['lotId'], 'lotKey': task['lotKey'], 'opIndex': task['opIndex'],
                'step': task['step'], 'fromMachine': g.resources[self.slots[key].resource]['id'],
                'toMachine': g.resources[resource]['id'],
                'neighborLotId': g.operations[next_key].task.get('lotId') if next_key is not None else None}

    def diagnostics(self, root, chosen, card, neighbor):
        g = self.graph
        lot = self.search.lots[root]
        result = []
        for index, key in enumerate(self.search.routes[root]):
            slot, old = chosen[key], self.slots[key]
            op = g.operations[key]
            if slot == old or op.kind == 'qtime':
                continue
            if op.kind == 'cp':
                result.append(self.cp_detail(key, slot.resource))
            else:
                detail = {'action': 'single-lot-bake-reflow', 'lotId': lot['id'], 'lotKey': root,
                          'opIndex': lot['routeTasks'][index]['opIndex'], 'step': 'BAKE',
                          'batchId': op.task['id'], 'chamber': op.task['chamber']}
                chain, original = g.chains[slot.resource], self.original_chains[slot.resource]
                following = next((node for node in chain[chain.index(key)+1:] if original.index(node) < original.index(key)), None)
                if following is not None:
                    detail.update(action='same-chamber-before', beforeBatchId=g.operations[following].task['id'],
                                  fromMachine=op.task['chamber'], toMachine=op.task['chamber'])
                result.append(detail)
        if neighbor is not None:
            result.append(dict(neighbor.detail, action='delayed-neighbor-placement'))
        for key in card.nodes:
            detail = self.cp_detail(key, card.resource, card.following)
            result.append(dict(detail, action='reuse-successor-card', fromCard=g.operations[key].state[1], toCard=card.card,
                               explicitCardType=g.ctx['data'].get('explicitCardTypes', {}).get(card.card),
                               entrancePreparationSavedMinutes=card.entrance/MINUTE_MS,
                               successorPreparationSavedMinutes=card.saving/MINUTE_MS))
        return result

    def has_budget(self, reserve=0):
        # The original repair already spent one zero-move calibration on this graph.
        return self.search.report['graphEvaluations'] + reserve + 1 < self.search.graph_budget

    def try_card(self, root, route_only, seed, neighbor, preferred):
        g = self.graph
        if route_only is None:
            self.rejected['cycle-or-frozen-resource'] += 1
            return None
        lost, last, delivery, routing_failures = self.search.assess(route_only)
        if not self.search.aggregate and (lost or self.late_victims(route_only) or delivery <= 0):
            self.rejected['route-or-neighbor-delivery'] += 1
            return None
        edit, chosen = seed
        best = None
        for base in preferred:
            candidates = self.card_edits(base.resource, {base.following})
            card = next((item for item in candidates if item.nodes == base.nodes and item.card == base.card), None)
            if card is None or not self.has_budget():
                continue
            previous = {node: g.operations[node] for node in card.nodes}
            for node, op in previous.items():
                g.operations[node] = op._replace(state=(op.state[0], card.card))
            try:
                candidate = self.search.trial(Edit({}, {}, {}, ()), 'suffix-and-card')
            finally:
                for node, op in previous.items():
                    g.operations[node] = op
            self.count['jointCardGraphs'] += 1
            _, _, gain, failures = self.search.assess(candidate)
            if candidate is not None and self.search.aggregate and not self.search.improves(candidate):
                failures.append('overall-objective')
            if candidate is not None and not self.search.aggregate and (self.late_victims(candidate) or gain <= 0):
                failures.append('route-or-neighbor-delivery')
            if candidate is not None and not self.search.aggregate and any(op.kind == 'bake' and len(op.task['lots']) > 1 and
                                             candidate.begin[key] != self.slots[key].begin for key, op in enumerate(g.operations)):
                failures.append('shared-bake-start')
            self.rejected.update(failures)
            if not failures:
                self.routing_only = {'completedWafers': sum(route_only.completed.values()), 'changeovers': route_only.monthly,
                                     'wholeScheduleChangeovers': route_only.whole, 'lastLotEnd': last,
                                     'lastResourceEnd': self.search.last_resource_end(route_only), 'occupiedThrough': route_only.span,
                                     'reasons': routing_failures}
                combined = Edit({i: list(g.chains[i]) for i in (edit.chains.keys() | (neighbor.chains.keys() if neighbor else set()))},
                                {key:g.assigned[key] for key in (edit.assignments.keys() | (neighbor.assignments.keys() if neighbor else set()))}, {}, ())
                selection = SuffixSelection(root, candidate, combined, card, self.diagnostics(root, chosen, card, neighbor))
                if not self.search.aggregate:
                    return selection
                if best is None or graph_rank(g, candidate) > graph_rank(g, best.plan):
                    best = selection
        return best

    def run(self):
        g = self.graph
        task_count = len(g.operations)
        if not self.has_budget(14):
            return None, {'skipReason': 'remaining-budget'}
        critical = self.critical_successors()
        preferred = [card for resource in range(len(g.machines)) for card in self.card_edits(resource, critical)]
        preferred.sort(key=lambda card: (critical[card.following], -card.saving, card.resource))
        if not preferred:
            return None, {'skipReason': 'no-legal-tail-card', **self.count}
        late = [key for key,lot in self.search.lots.items() if lot['complete'] >= g.cutoff]
        late.sort(key=lambda key: (self.search.lots[key]['complete'], -self.search.lots[key]['wafer'], key))
        root = next((key for key in late if self.optimistic_end(key) < g.cutoff), None)
        if root is None:
            return None, {'skipReason': 'no-optimistic-suffix', **self.count}
        proposals = []
        seen = set()
        for path in self.routes(root):
            if not self.has_budget(2):
                break
            edit = self.change_order(path)
            signature = tuple((res,tuple(line)) for res,line in edit.chains.items())
            if signature in seen:
                continue
            seen.add(signature)
            self.count['suffixGraphs'] += 1
            plan = self.search.trial(edit, 'suffix-order')
            if plan is None:
                self.rejected['cycle-or-frozen-resource'] += 1
                continue
            if self.search.improves(plan):
                _, last, gain, _ = self.search.assess(plan)
                self.search.register(plan, [edit], root, last, gain)
            if not self.search.aggregate and plan.end[self.search.routes[root][-1]] >= g.cutoff:
                self.rejected['target-still-late'] += 1
                continue
            victims = self.late_victims(plan)
            if not self.search.aggregate and len(victims) > 1:
                self.rejected['multiple-delayed-neighbors'] += 1
                continue
            proposals.append((len(victims), -sum(plan.completed.values()), plan.span, plan, edit, path, victims))
        selected = None
        for _, _, _, plan, edit, path, victims in sorted(proposals, key=lambda p: p[:3])[:2]:
            restore = _apply_edit(g, edit)
            try:
                if not victims:
                    selected = self.try_card(root, plan, (edit,path), None, preferred[:2])
                else:
                    route = self.search.routes[victims[0]]
                    delayed = (key for key in route if g.operations[key].kind == 'cp' and
                               plan.end[key] > self.reference.end[key] and g.assigned[key] not in g.locked_cp)
                    for key in delayed:
                        for extra in self.neighbor_positions(key, plan):
                            if not self.has_budget(1):
                                break
                            self.count['neighborGraphs'] += 1
                            pure = self.search.trial(extra, 'suffix-neighbor')
                            undo = _apply_edit(g, extra)
                            try:
                                selected = self.try_card(root, pure, (edit,path), extra, preferred[:2])
                            finally:
                                _apply_edit(g, undo)
                            if selected is not None:
                                break
                        if selected is not None or not self.has_budget(1):
                            break
            finally:
                _apply_edit(g, restore)
            if selected is not None:
                break
        report = {'targetLotId': self.search.lots[root]['id'], 'candidateFound': selected is not None,
                  'rejected': dict(self.rejected), 'boundPositionBudget': MAX_BOUND_POSITIONS,
                  'routePositionBudget': MAX_ROUTE_POSITIONS, 'neighborPositionBudget': MAX_ROUTE_POSITIONS, **self.count}
        if selected is None:
            report['skipReason'] = 'no-protected-suffix-card-gain'
        else:
            report['routingOnly'] = self.routing_only
            report['otherCpProcessingClocksChanged'] = sum(op.kind == 'cp' and op.task['lotKey'] != root and
                selected.plan.end[key] != self.slots[key].end for key,op in enumerate(g.operations))
            report['singletonBakeStartChanges'] = sum(self.singleton(key) and selected.plan.begin[key] != self.slots[key].begin
                                                       for key in range(task_count))
        return selected, report
