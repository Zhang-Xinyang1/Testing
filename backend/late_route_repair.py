"""Continue a tardy route whose CP1 is already within its physical deadline."""
from bisect import bisect_left
from collections import defaultdict
from itertools import islice, zip_longest

from cp_delivery import Edit, _apply_edit
from cp_reassignment import DAY_MS
from lot_delivery_repair import Slot

MAX_GRAPHS = 90
MAX_POSITIONS = 15_000
MAX_CP_SLOTS = 16
MAX_TAIL_OPERATIONS = 4
MAX_TAIL_SLOTS = 4


class LateRouteRepair:
    def __init__(self, search):
        self.search = search
        self.graph = search.graph
        self.predecessors = defaultdict(list)
        for before, after in sorted(self.graph.edges):
            self.predecessors[after].append(before)
        self.initial_evaluations = search.report['graphEvaluations']
        self.budget = min(MAX_GRAPHS, search.call_limit - self.initial_evaluations)
        self.report = {'applied': False, 'graphEvaluations': 0, 'evaluationBudget': self.budget,
                       'positionsChecked': 0, 'positionBudget': MAX_POSITIONS, 'stages': []}

    def ready(self, plan, key):
        return max(self.graph.release[key], max((plan.end[parent] for parent in self.predecessors[key]), default=0))

    def latest(self, key):
        return self.graph.cutoff - self.search.suffix[key] + self.graph.operations[key].processing

    def target(self):
        graph, plan = self.graph, self.search.reference
        candidates = []
        for root, route in self.search.routes.items():
            first = graph.operations[route[0]]
            if (first.kind != 'cp' or first.task['step'] != 'CP1' or plan.end[route[-1]] < graph.cutoff or
                    plan.end[route[0]] >= self.latest(route[0])):
                continue
            overdue = [index for index, key in enumerate(route[1:], 1)
                       if graph.operations[key].kind == 'cp' and plan.end[key] >= self.latest(key)]
            if len(overdue) < 2:
                continue
            wait_ratio = max((plan.begin[route[index]] - self.ready(plan, route[index])) /
                             max(1, graph.operations[route[index]].processing) for index in overdue)
            if wait_ratio > 1:
                candidates.append((-wait_ratio, -self.search.lots[root]['wafer'], root, overdue[0]))
        return min(candidates, default=None)

    def prior(self, plan, resource, line, pos):
        graph = self.graph
        if pos:
            key = line[pos - 1]
            operation = graph.operations[key]
            return plan.end[key] + operation.cooldown, operation.state
        machine = graph.resources[resource]
        return graph.cp_anchors.get(resource, (graph.start, (machine.get('initialRecipe'), machine.get('initialCard'))))

    def cp_slots(self, plan, key, *, tail=False):
        graph = self.graph
        op = graph.operations[key]
        source = graph.assigned[key]
        if not self.search.can_run(key, source):
            return
        source_line = graph.chains[source]
        previous_index = source_line.index(key)
        without = source_line[:previous_index] + source_line[previous_index + 1:]
        removal = graph.insertion_cost(without, previous_index, key, source)
        ready = self.ready(plan, key)
        deadline = self.search.reference.span if tail else min(self.latest(key), plan.end[key])
        choices = []
        for destination, machine in enumerate(graph.machines):
            if self.report['positionsChecked'] >= MAX_POSITIONS:
                break
            if (tail and destination == source) or not self.search.can_run(key, destination):
                continue
            line = without if destination == source else graph.chains[destination]
            times = [plan.begin[node] for node in line]
            earliest = max(graph.cutoff, ready - 2 * DAY_MS) if tail else ready - 2 * DAY_MS
            for pos in range(bisect_left(times, earliest), len(line) + 1):
                if self.report['positionsChecked'] >= MAX_POSITIONS:
                    break
                self.report['positionsChecked'] += 1
                if destination == source and pos == previous_index:
                    continue
                neighbor = line[pos] if pos < len(line) else -1
                following = graph.operations[neighbor] if neighbor >= 0 else None
                free, state = self.prior(plan, destination, line, pos)
                at = max(ready, free)
                lower_end = at + op.processing
                if lower_end > deadline or (lower_end == deadline and not tail):
                    break
                if not tail and state != op.state and (following is None or following.state != op.state):
                    continue
                gain = removal - graph.insertion_cost(line, pos, key, destination)
                if gain < 0:
                    continue
                empty = not pos and destination not in graph.cp_anchors and graph.initial_empty[machine['id']]
                _, recipe, card = graph.setup(state, op.state, empty)
                duration = op.processing + recipe + card
                finish = graph.gap(machine['_blocks'], at, duration, True) + duration
                if finish > deadline or (finish == deadline and not tail):
                    continue
                next_start = plan.begin[neighbor] if neighbor >= 0 else deadline
                if tail:
                    rank = (max(0, finish - next_start, finish - plan.end[key]), -gain, abs(finish - plan.end[key]))
                else:
                    changed_setup = (sum(graph.setup(op.state, following.state)[1:]) -
                                     sum(graph.setup(state, following.state, empty)[1:])) if following is not None else 0
                    risk = max(0, finish - next_start + changed_setup) if following is not None else 0
                    rank = (risk, deadline - finish, destination != source)
                choices.append((rank, finish, Slot(key, destination, neighbor, False)))
        ranked = sorted(choices)
        if tail:
            yield from (self.search.edit(slot) for _, _, slot in ranked[:MAX_TAIL_SLOTS])
            return
        early = sorted(choices, key=lambda option: (option[1], option[0], option[2]))
        used = set()
        for pair in zip_longest(ranked, early):
            for candidate in pair:
                if candidate is not None and candidate[2] not in used:
                    used.add(candidate[2])
                    yield self.search.edit(candidate[2])

    def bake_slot(self, plan, key, root):
        graph = self.graph
        operation = graph.operations[key]
        resource = graph.assigned[key]
        line = graph.chains[resource]
        position = line.index(key)
        ready = self.ready(plan, key)
        duration = operation.processing + operation.cooldown
        if not position or operation.task['start'] < graph.start or plan.begin[key] - ready < duration:
            return None
        count = self.report['positionsChecked'] + position
        if count > MAX_POSITIONS:
            return None
        self.report['positionsChecked'] = count
        earlier = bisect_left([plan.begin[node] for node in line[:position]], ready)
        if earlier and self.prior(plan, resource, line, earlier)[0] > ready:
            earlier -= 1
        if earlier >= position:
            return None
        prior, _ = self.prior(plan, resource, line, earlier)
        estimated = graph.gap(graph.resources[resource]['_blocks'], max(ready, prior), duration, True)
        if estimated >= plan.begin[key]:
            return None
        reordered = line[:earlier] + [key] + line[earlier:position] + line[position + 1:]
        batch = operation.task['id']
        following = graph.operations[line[earlier]].task['id']
        chamber = graph.resources[resource]['id']
        members = [{'lotKey': lot['key'], 'lotId': lot['id'], 'opIndex': lot['routeTasks'][route.index(key)]['opIndex']}
                   for lot, route in graph.lot_routes if key in route]
        target = next(member for member in members if member['lotKey'] == root)
        return Edit({resource: reordered}, {}, {**target, 'action': 'same-chamber-before', 'step': 'BAKE',
                    'batchId': batch, 'chamber': chamber, 'beforeBatchId': following, 'batchMembers': members,
                    'fromMachine': chamber, 'toMachine': chamber},
                    (key, resource, earlier))

    def tail_slots(self, plan, route):
        graph = self.graph
        _, source = max(((plan.end[line[-1]] + graph.operations[line[-1]].cooldown, resource)
                         for resource, line in enumerate(graph.chains) if line), default=(0, -1))
        if source < 0 or source >= len(graph.machines) or source in graph.locked_cp:
            return
        line = graph.chains[source]
        if plan.end[line[-1]] <= self.search.resource_end:
            return
        possible = [key for key in line if plan.begin[key] >= graph.cutoff and key not in route]
        possible.sort(key=lambda key: (graph.operations[key].processing, key))
        for key in possible[:MAX_TAIL_OPERATIONS]:
            yield from self.cp_slots(plan, key, tail=True)

    def trial(self, edit, phase, first):
        self.report['graphEvaluations'] += 1
        outcome = self.search.trial(edit, phase)
        lost, last, delivery, failures = self.search.assess(outcome)
        if not self.search.aggregate and outcome is not None and (outcome.begin[first], outcome.end[first]) != (
                self.search.reference.begin[first], self.search.reference.end[first]):
            failures.append('target-cp1-timing-changed')
        self.search.rejected.update(failures)
        return outcome, lost, last, delivery, failures

    def run(self):
        if self.budget < 12:
            return dict(self.report, skipReason='remaining-budget')
        target = self.target()
        if target is None:
            return dict(self.report, skipReason='no-stalled-route')
        _, _, root, first_overdue = target
        route = self.search.routes[root]
        first = route[0]
        self.report['lotId'] = self.search.lots[root]['id']
        self.report['firstLateStep'] = self.graph.operations[route[first_overdue]].task['step']
        plan = self.search.reference
        edits, undo = [], []
        try:
            for key in route[first_overdue:]:
                operation = self.graph.operations[key]
                if operation.kind == 'bake':
                    edit = self.bake_slot(plan, key, root)
                    candidates = [edit] if edit is not None else []
                elif operation.kind == 'cp':
                    candidates = islice(self.cp_slots(plan, key), MAX_CP_SLOTS)
                else:
                    continue
                best_step = None
                for edit in islice(candidates, self.budget - self.report['graphEvaluations']):
                    phase = 'continuation-' + operation.kind
                    outcome, lost, last, delivery, failures = self.trial(edit, phase, first)
                    if outcome is not None and self.search.improves(outcome):
                        self.search.register(outcome, edits + [edit], root, last, delivery)
                    if outcome is None or outcome.end[key] >= plan.end[key] or (
                            operation.kind == 'bake' and failures) or 'target-cp1-timing-changed' in failures:
                        continue
                    overrun = max(0, outcome.span - self.search.reference.span, last - self.search.last,
                                  self.search.last_resource_end(outcome) - self.search.resource_end)
                    rank = ((-delivery, outcome.monthly, outcome.whole, outcome.end[route[-1]], outcome.end[key])
                            if self.search.aggregate else (len(failures), sum(lost.values()), overrun, outcome.end[route[-1]],
                            outcome.end[key], -delivery, outcome.monthly, outcome.whole))
                    if best_step is None or rank < best_step[0]:
                        best_step = (rank, edit, outcome, last, delivery, failures)
                if best_step is None:
                    continue
                _, edit, plan, last, delivery, failures = best_step
                edits.append(edit)
                undo.append(_apply_edit(self.graph, edit))
                self.report['stages'].append({'edit': edit.detail, 'targetEnd': plan.end[route[-1]],
                                              'operationEnd': plan.end[key], 'failures': failures})
                if not self.search.aggregate and delivery > 0 and not failures:
                    self.search.register(plan, edits[:], root, last, delivery)
            _, _, delivery, failures = self.search.assess(plan)
            if delivery > 0 and failures == ['end-boundary']:
                terminal_before = max(plan.span - self.search.reference.span,
                                      self.search.last_resource_end(plan) - self.search.resource_end)
                self.report['terminalOverrunBeforeRepairMs'] = terminal_before
                for edit in islice(self.tail_slots(plan, route), self.budget - self.report['graphEvaluations']):
                    outcome, _, last, gain, rejected = self.trial(edit, 'continuation-terminal', first)
                    if not rejected and gain >= delivery:
                        self.search.register(outcome, edits + [edit], root, last, gain)
        finally:
            for previous in reversed(undo):
                _apply_edit(self.graph, previous)
        if self.search.best is None:
            return dict(self.report, skipReason='no-protected-delivery-gain')
        if not self.search.aggregate:
            self.report['targetCp1TimingUnchanged'] = True
        return dict(self.report, applied=True)
