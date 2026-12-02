"""Bounded CP sequence search on an already decoded schedule."""
import math
from collections import Counter, deque
from functools import lru_cache
from itertools import groupby
from typing import NamedTuple

from changeovers import CHANGE_TYPES, machine_changeovers, transition
from input_rules import parse_datetime
from platforms import card_type_allows, dedicated_card_types
from schedule_ranking import graph_rank, overall_mode, rank

MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS
MAX_EVALUATIONS = 320
MAX_NODE_VISITS = 1_000_000
MAX_BLOCK_EVALUATIONS = 800
MAX_BLOCK_NODE_VISITS = 2_000_000


def _instant(value):
    return parse_datetime(value).timestamp() * 1000


def _wip_protection(ctx):
    """Anchor ongoing CP and reserve BAKE occupancy in the original calendar."""
    groups = {'cp': [], 'bake': [], 'waiting': []}
    unsupported, cp_intervals = [], {}
    resources = ctx['machines'] + ctx['chambers']
    machine_ids = {resource['id']: index for index, resource in enumerate(ctx['machines'])}
    chamber_ids = {resource['id']: index for index, resource in enumerate(ctx['chambers'], len(ctx['machines']))}
    for wip in ctx['wip']:
        key, eqp, chamber = wip.get('lotKey'), wip.get('eqp'), wip.get('chamber')
        if key and wip.get('lotId') and not eqp and not chamber and not (wip.get('recipe') or wip.get('card')):
            groups['waiting'].append(key)
            continue
        idx = chamber_ids.get(chamber) if chamber else machine_ids.get(eqp)
        kind = 'bake' if chamber else 'cp'
        if key and idx is not None:
            resource = resources[idx]
            try:
                begin, end = _instant(wip.get('start')), _instant(wip.get('end'))
            except (ValueError, OverflowError):
                begin = end = 0
            if (resource.get('eqp', resource['id']) == eqp and wip in resource.get('wip', ()) and begin < end
                    and any(left <= begin and end <= right for left, right in resource['_blocks'])):
                groups[kind].append(key)
                if kind == 'cp':
                    cp_intervals.setdefault(idx, []).append((begin, end, wip))
                continue
        unsupported.append(key or wip.get('lotId'))
    anchors, frozen = {}, {}
    for idx, intervals in cp_intervals.items():
        active = [interval for interval in intervals if interval[1] >= ctx['start']]
        if any(begin > ctx['start'] for begin, _, _ in active):
            frozen[idx] = 'future-cp-wip'
        elif len(active) > 1:
            frozen[idx] = 'multiple-cp-wip-at-start'
        elif active:
            _, end, wip = active[0]
            anchors[idx] = (end, (wip.get('recipe'), None if wip.get('cardInferred') else wip.get('card') or None))
    return frozen, anchors, dict(groups, anchoredCpMachines=[ctx['machines'][idx]['id'] for idx in sorted(anchors)],
                                 frozenCpMachines=[ctx['machines'][idx]['id'] for idx in sorted(frozen)],
                                 frozenCpReasons={ctx['machines'][idx]['id']: frozen[idx] for idx in sorted(frozen)},
                                 unsupported=unsupported)


class Operation(NamedTuple):
    task: dict
    kind: str
    processing: float
    cooldown: float
    state: tuple = (None, None)


class LocalSchedule(NamedTuple):
    begin: list
    end: list
    prep: list
    completed: Counter
    monthly: int
    whole: int
    span: float


class ScheduleGraph:
    def __init__(self, ctx, gap, locked_cp=(), cp_anchors=None, *, fixed_cp_times=None):
        self.ctx = ctx
        self.gap = gap
        self.start, self.cutoff = ctx['start'], ctx['monthEnd']
        self.machines = ctx['machines']
        self.resources = self.machines + ctx['chambers']
        self.locked_cp = locked_cp
        self.cp_anchors = cp_anchors or {}
        self.fixed_changes = [0, 0]
        for idx in locked_cp:
            machine = dict(self.machines[idx])
            for count_idx, end in enumerate((self.cutoff, math.inf)):
                machine_changeovers(machine, self.start, end, _instant, False)
                self.fixed_changes[count_idx] += machine['changeoverCount']
        self.initial_empty = {e['id']: e.get('cardEmpty', False) for e in ctx['data'].get('eqp', ())}
        self.banned = {(str(r['eqp']), str(r['recipe'])) for r in ctx['data'].get('constraints', ())}
        self.card_types = dedicated_card_types(ctx['data'])
        self.operations, self.assigned, self.release, self.chains = [], [], [], []
        self.lot_routes = []
        self.edges = set()
        cp_ids, batch_ids = {}, {}
        for resource_index, resource in enumerate(self.resources):
            chain = []
            if resource_index < len(self.machines):
                for task in resource['tasks']:
                    op = Operation(task, 'cp', task['duration'], 0, (task['recipe'], task['card']))
                    idx = self._add(op, resource_index)
                    cp_ids[task['lotKey'], task['opIndex']] = idx
                    chain.append(idx)
            else:
                for batch in resource['batches']:
                    op = Operation(batch, 'bake', batch['release'] - batch['start'], batch['end'] - batch['release'])
                    idx = self._add(op, resource_index)
                    batch_ids[batch['id']] = idx
                    chain.append(idx)
            self.chains.append(chain)
        self.fixed_cp_times = {cp_ids[key]: interval for key, interval in (fixed_cp_times or {}).items()}
        for lot in ctx['lots']:
            route = []
            for task in lot['routeTasks']:
                if task.get('kind') == 'cp':
                    idx = cp_ids[lot['key'], task['opIndex']]
                elif task['step'] == 'BAKE':
                    idx = batch_ids[task['batchId']]
                else:
                    idx = self._add(Operation(task, 'qtime', task['end'] - task['start'], 0), None)
                if route:
                    self.edges.add((route[-1], idx))
                else:
                    ready = max(self.start, _instant(lot['release']))
                    self.release[idx] = max(self.release[idx], ready)
                route.append(idx)
            self.lot_routes.append((lot, route))
        self.successors = [[] for _ in self.operations]
        self.indegree = [0] * len(self.operations)
        for source, dest in sorted(self.edges):
            self.successors[source].append(dest)
            self.indegree[dest] += 1
        card_minutes = ctx['data'].get('cardSetupMinutes') or {}

        @lru_cache(maxsize=4096)
        def setup(previous, incoming, empty=False):
            category, recipe, card = transition(*previous, *incoming, card_minutes, empty)
            return category, recipe * MINUTE_MS, card * MINUTE_MS

        self.setup = setup

    def _add(self, operation, resource):
        index = len(self.operations)
        self.operations.append(operation)
        self.assigned.append(resource)
        self.release.append(self.start)
        return index

    def original_score(self):
        completions = Counter()
        for lot, _ in self.lot_routes:
            if self.start <= lot['complete'] < self.cutoff:
                completions[lot['prod']] += lot['wafer']
        monthly, whole = self.fixed_changes
        for idx, machine in enumerate(self.machines):
            if idx in self.locked_cp:
                continue
            for task in machine['tasks'][int(idx not in self.cp_anchors):]:
                if task['setupCategory'] in CHANGE_TYPES:
                    monthly += task['start'] < self.cutoff
                    whole += 1
        span = max([self.start] + [lot['complete'] for lot, _ in self.lot_routes])
        return completions, monthly, whole, span

    def calculate(self):
        self.fixed_predecessor_conflict = False
        self.card_type_conflict = False
        count = len(self.operations)
        remaining = self.indegree.copy()
        following = [-1] * count
        preparation = [None] * count
        changes = [False] * count
        ready = self.release.copy()
        for res, sequence in enumerate(self.chains):
            if not sequence:
                continue
            if self.card_types and res < len(self.machines) and any(
                    not self.card_allowed(self.operations[key].state[1], res) for key in sequence):
                self.card_type_conflict = True
                return None
            for left, right in zip(sequence, sequence[1:]):
                following[left] = right
                remaining[right] += 1
            if res < len(self.machines) and res not in self.locked_cp:
                machine = self.machines[res]
                prior = (machine['initialRecipe'], machine['initialCard'])
                anchored = res in self.cp_anchors
                if anchored:
                    release, prior = self.cp_anchors[res]
                    ready[sequence[0]] = max(ready[sequence[0]], release)
                for index, key in enumerate(sequence):
                    state = self.operations[key].state
                    prep = self.setup(prior, state, not anchored and index == 0 and self.initial_empty[machine['id']])
                    preparation[key] = (prior, *prep)
                    changes[key] = (index > 0 or anchored) and prep[0] in CHANGE_TYPES
                    prior = state
        begin, end = [0] * count, [0] * count
        queue = deque(index for index, indegree in enumerate(remaining) if not indegree)
        seen, monthly = 0, self.fixed_changes[0]
        while queue:
            key = queue.popleft()
            seen += 1
            op = self.operations[key]
            res = self.assigned[key]
            prep = preparation[key]
            setup_ms = prep[2] + prep[3] if prep else 0
            at = ready[key]
            if res in self.locked_cp:
                begin[key], started, end[key] = (op.task[field] for field in ('blockStart', 'start', 'end'))
                if at > begin[key]:
                    self.fixed_predecessor_conflict = True
                    return None
            elif key in self.fixed_cp_times:
                started, end[key] = self.fixed_cp_times[key]
                begin[key] = started - setup_ms
                if (begin[key] < at or res is None
                        or self.gap(self.resources[res]['_blocks'], begin[key], end[key] - begin[key], True)
                        != begin[key]):
                    self.fixed_predecessor_conflict = True
                    return None
            else:
                if res is not None:
                    at = self.gap(self.resources[res]['_blocks'], at, setup_ms + op.processing + op.cooldown, True)
                begin[key] = at
                started = at + setup_ms
                end[key] = started + op.processing
            monthly += changes[key] and self.start <= started < self.cutoff
            for succ in self.successors[key]:
                if ready[succ] < end[key]:
                    ready[succ] = end[key]
                remaining[succ] -= 1
                if not remaining[succ]:
                    queue.append(succ)
            next_on_resource = following[key]
            if next_on_resource >= 0:
                free_at = end[key] + op.cooldown
                if ready[next_on_resource] < free_at:
                    ready[next_on_resource] = free_at
                remaining[next_on_resource] -= 1
                if not remaining[next_on_resource]:
                    queue.append(next_on_resource)
        if seen != count:
            return None
        completed = Counter()
        for lot, route in self.lot_routes:
            if self.start <= end[route[-1]] < self.cutoff:
                completed[lot['prod']] += lot['wafer']
        horizon = max([self.start] + [end[key] + op.cooldown for key, op in enumerate(self.operations)])
        return LocalSchedule(begin, end, preparation, completed, monthly, sum(changes) + self.fixed_changes[1], horizon)

    def insertion_cost(self, chain, pos, key, resource=None):
        def edge(left, right):
            if right is None:
                return False
            if left is None:
                anchor = self.cp_anchors.get(resource)
                if anchor is None:
                    return False
                prior = anchor[1]
            else:
                prior = self.operations[left].state
            return self.setup(prior, self.operations[right].state)[0] in CHANGE_TYPES

        previous = chain[pos - 1] if pos else None
        following = chain[pos] if pos < len(chain) else None
        return edge(previous, key) + edge(key, following) - edge(previous, following)

    def compatible(self, target, machine, state):
        dest = self.machines[target]
        return (target not in self.locked_cp and dest['type'] == machine['type'] and dest['available']
                and (dest['id'], state[0]) not in self.banned and self.card_allowed(state[1], target))

    def card_allowed(self, card, resource):
        return card_type_allows(self.card_types, card, self.machines[resource]['type'])

    def apply(self, solution):
        moves = []
        for index, op in enumerate(self.operations):
            task = op.task
            begin, end = solution.begin[index], solution.end[index]
            if op.kind == 'cp':
                if self.assigned[index] in self.locked_cp:
                    continue
                machine = self.resources[self.assigned[index]]
                prior, category, recipe_ms, card_ms = solution.prep[index]
                start = self.fixed_cp_times[index][0] if index in self.fixed_cp_times else begin + recipe_ms + card_ms
                if task['machine'] != machine['id'] or task['start'] != start or task['end'] != end:
                    move = {
                        'lotKey': task['lotKey'], 'lotId': task['lotId'], 'ppn': task['prod'], 'step': task['step'],
                        'opIndex': task['opIndex'], 'fromMachine': task['machine'], 'toMachine': machine['id'],
                        'originalStart': task['start'], 'originalEnd': task['end'], 'start': start, 'end': end,
                    }
                    if task.get('type') and task['type'] != machine['type']:
                        move.update(fromType=task['type'], toType=machine['type'], recipe=task['recipe'],
                                    card=task['card'], processingMinutes=op.processing / MINUTE_MS,
                                    beforePrepMinutes=task['setup'] / MINUTE_MS,
                                    afterPrepMinutes=(recipe_ms + card_ms) / MINUTE_MS)
                    moves.append(move)
                task.update(machine=machine['id'], eqp=machine['id'], start=start, end=end, blockStart=begin,
                            type=machine['type'],
                            setup=recipe_ms + card_ms, fromRecipe=prior[0], fromCard=prior[1], setupCategory=category,
                            recipePrepMs=recipe_ms, cardPrepMs=card_ms,
                            setupChanged=category != 'unchanged' and recipe_ms + card_ms > 0,
                            changeoverOpportunity=None)
            elif op.kind == 'bake':
                warmup = task['processStart'] - task['start']
                task.update(start=begin, processStart=begin + warmup, processEnd=end, release=end,
                            end=end + op.cooldown, ready=self.start)
            else:
                task.update(start=begin, end=end)
        for lot, route in self.lot_routes:
            ready = max(self.start, _instant(lot['release']))
            for task, key in zip(lot['routeTasks'], route):
                op = self.operations[key]
                if op.kind == 'bake':
                    batch = op.task
                    batch['ready'] = max(batch['ready'], ready)
                    task.update(start=batch['start'], processStart=batch['processStart'],
                                end=batch['release'], resourceEnd=batch['end'])
                    lot.update(bakeStart=batch['start'], bakeEnd=batch['release'])
                elif op.kind == 'cp':
                    lot['cpEnd'] = task['end']
                lot['ready'] = ready
                ready = solution.end[key]
            lot.update(complete=ready, status='on-time' if ready < self.cutoff else 'late-month')
        for index, resource in enumerate(self.resources):
            if index in self.locked_cp:
                continue
            tasks = [self.operations[key].task for key in self.chains[index]]
            resource['free'] = tasks[-1]['end'] if tasks else self.start
            if index >= len(self.machines):
                resource['batches'] = tasks
                continue
            anchor_end, anchor_state = self.cp_anchors.get(index, (
                self.start - 1, (resource['initialRecipe'], resource['initialCard'])))
            resource.update(tasks=tasks, intervals=[[t['blockStart'], t['end']] for t in tasks],
                            prodMs=sum(t['duration'] for t in tasks), setupMs=sum(t['setup'] for t in tasks),
                            setupCount=sum(t['card'] != t['fromCard'] for t in tasks),
                            recipe=tasks[-1]['recipe'] if tasks else anchor_state[0],
                            card=tasks[-1]['card'] if tasks else anchor_state[1],
                            empty=not tasks and index not in self.cp_anchors and self.initial_empty[resource['id']],
                            lastKind='production' if tasks else 'wip' if index in self.cp_anchors else 'initial',
                            cardUpdatedAt=tasks[-1]['end'] if tasks else anchor_end)
        return moves


def _move_blocks(graph, evaluate, report, budget):
    operations = graph.operations
    for _ in range(3):
        accepted = report['acceptedMoves']
        for source, machine in enumerate(graph.machines):
            if source in graph.locked_cp:
                continue
            chain = graph.chains[source]
            runs = [list(run) for _, run in groupby(chain, key=lambda key: operations[key].state)]
            for block in runs:
                if report['graphEvaluations'] >= budget:
                    return
                first = block[0]
                node = operations[first]
                if not 2 <= len(block) <= 8 or not all(node.state) or first not in chain or node.task['start'] >= graph.cutoff:
                    continue
                index = chain.index(first)
                if chain[index:index + len(block)] != block:
                    continue
                shorter = chain[:index] + chain[index + len(block):]
                saved = graph.insertion_cost(shorter, index, first, source)
                choices = []
                for target in range(len(graph.machines)):
                    if not graph.compatible(target, machine, node.state):
                        continue
                    sequence = shorter if target == source else graph.chains[target]
                    for pos, key in enumerate(sequence, 1):
                        prior = operations[key]
                        if prior.state != node.state or (pos < len(sequence) and operations[sequence[pos]].state == node.state):
                            continue
                        distance = abs(prior.task['end'] - node.task['blockStart'])
                        if distance > 5 * DAY_MS:
                            continue
                        gain = saved - graph.insertion_cost(sequence, pos, first, target)
                        if gain > 0:
                            choices.append((-gain, distance, target, pos))
                for _, _, target, pos in sorted(choices)[:8]:
                    if report['graphEvaluations'] >= budget:
                        return
                    other = graph.chains[target]
                    sequence = shorter if target == source else other
                    ordering = sequence[:pos] + block + sequence[pos:]
                    graph.chains[source], graph.chains[target] = shorter, ordering
                    for key in block:
                        graph.assigned[key] = target
                    if evaluate():
                        chain = graph.chains[source]
                        report['acceptedMoves'] += 1
                        report['acceptedBlockOperations'] += len(block)
                        break
                    graph.chains[source], graph.chains[target] = chain, other
                    for key in block:
                        graph.assigned[key] = source
        if report['acceptedMoves'] == accepted:
            break


def reassign_cp(ctx, gap, *, blocks=False):
    report = {'graphEvaluations': 0, 'validGraphEvaluations': 0, 'cyclesRejected': 0, 'acceptedMoves': 0,
              'fixedPredecessorConflicts': 0, 'monthlySavings': 0, 'wholeScheduleSavings': 0,
              'completedWaferGain': 0, 'applied': False, 'moves': []}
    locked, anchors, protection = _wip_protection(ctx)
    if ctx['wip']:
        report['wipProtection'] = protection
    if protection['unsupported']:
        return dict(report, skipReason='unresolved-wip')
    if ctx['wip'] and not blocks:
        # Keep the GA's candidate selection unchanged; WIP-aware moves run after selection.
        return dict(report, skipReason='wip-protected-in-block-search')
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route')
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    original_completed, original_monthly, original_whole, original_span = graph.original_score()
    original_horizon = max([original_span] + [op.task['end'] for op in graph.operations])
    report['before'] = {'completedWafers': sum(original_completed.values()), 'changeovers': original_monthly,
                        'wholeScheduleChangeovers': original_whole, 'lastLotEnd': original_span,
                        'occupiedThrough': original_horizon}
    completed, monthly, whole = original_completed, original_monthly, original_whole
    wafer_count = sum(completed.values())
    solution = None
    aggregate = overall_mode(ctx.get('options', {}))
    selected_rank = rank(wafer_count, monthly, whole, original_span, original_horizon)
    cap, visits = ((MAX_BLOCK_EVALUATIONS, MAX_BLOCK_NODE_VISITS) if blocks else (MAX_EVALUATIONS, MAX_NODE_VISITS))
    evaluation_budget = min(cap, visits // max(1, len(graph.operations)))
    report['evaluationBudget'] = evaluation_budget

    def evaluate():
        nonlocal completed, monthly, whole, solution, wafer_count, selected_rank
        report['graphEvaluations'] += 1
        candidate = graph.calculate()
        if candidate is None:
            reason = 'fixedPredecessorConflicts' if graph.fixed_predecessor_conflict else 'cyclesRejected'
            report[reason] += 1
            return False
        report['validGraphEvaluations'] += 1
        count = sum(candidate.completed.values())
        if aggregate:
            key = graph_rank(graph, candidate)
            if key <= selected_rank:
                return False
            selected_rank = key
        else:
            if (candidate.monthly > monthly or candidate.whole > whole or candidate.span > original_horizon or
                    any(candidate.completed[ppn] < q for ppn, q in completed.items()) or
                    any(candidate.end[route[-1]] > original_span for _, route in graph.lot_routes)):
                return False
            if candidate.monthly == monthly and count <= wafer_count:
                return False
        solution = candidate
        completed, monthly, whole = candidate.completed, candidate.monthly, candidate.whole
        wafer_count = count
        return True

    if blocks:
        report['acceptedBlockOperations'] = 0
        _move_blocks(graph, evaluate, report, evaluation_budget)
    else:
        _move_individual_ops(graph, evaluate, report, evaluation_budget)
    final_lot_end = max(solution.end[route[-1]] for _, route in graph.lot_routes) if solution else original_span
    report['after'] = {'completedWafers': wafer_count, 'changeovers': monthly, 'wholeScheduleChangeovers': whole,
                       'lastLotEnd': final_lot_end, 'occupiedThrough': solution.span if solution else original_horizon}
    report['deliveryGainsByPpn'] = dict(completed - original_completed)
    if solution is not None:
        report.update(applied=True, monthlySavings=original_monthly - monthly, wholeScheduleSavings=original_whole - whole,
                      completedWaferGain=wafer_count - sum(original_completed.values()),
                      horizonEnd=solution.span, moves=graph.apply(solution))
    return report


def _move_individual_ops(graph, evaluate, report, evaluation_budget):
    if evaluation_budget:
        report['earlierScheduleAccepted'] = evaluate()
    for _ in range(3):
        accepted = report['acceptedMoves']
        for res in range(len(graph.machines)):
            if res in graph.locked_cp:
                continue
            chain = graph.chains[res]
            for i in range(1, len(chain) - 2):
                if report['graphEvaluations'] >= evaluation_budget:
                    break
                state = graph.operations[chain[i]].state
                if (graph.operations[chain[i]].task['start'] >= graph.cutoff or
                        graph.operations[chain[i + 1]].state == state):
                    continue
                for j in range(i + 2, min(len(chain), i + 10)):
                    if report['graphEvaluations'] >= evaluation_budget:
                        break
                    if graph.operations[chain[j]].state != state:
                        continue
                    key = chain[j]
                    shortened = chain[:j] + chain[j + 1:]
                    if graph.insertion_cost(shortened, i + 1, key) >= graph.insertion_cost(shortened, j, key):
                        continue
                    ordering = shortened[:i + 1] + [key] + shortened[i + 1:]
                    graph.chains[res] = ordering
                    if evaluate():
                        chain = ordering
                        report['acceptedMoves'] += 1
                        break
                    graph.chains[res] = chain
        if report['acceptedMoves'] == accepted:
            break
    for _ in range(2):
        accepted = report['acceptedMoves']
        for res, machine in enumerate(graph.machines):
            if res in graph.locked_cp:
                continue
            for key in graph.chains[res][:]:
                if report['graphEvaluations'] >= evaluation_budget:
                    break
                chain = graph.chains[res]
                idx = chain.index(key)
                node = graph.operations[key]
                if not idx or node.task['start'] >= graph.cutoff:
                    continue
                shorter = chain[:idx] + chain[idx + 1:]
                savings = graph.insertion_cost(shorter, idx, key)
                alternatives = []
                for target in range(len(graph.machines)):
                    if target == res or not graph.compatible(target, machine, node.state):
                        continue
                    sequence = graph.chains[target]
                    for pos, other in enumerate(sequence, 1):
                        prev = graph.operations[other]
                        if prev.state != node.state or (pos < len(sequence) and graph.operations[sequence[pos]].state == node.state):
                            continue
                        delay = abs(prev.task['end'] - node.task['blockStart'])
                        if delay > 4 * DAY_MS:
                            continue
                        gain = savings - graph.insertion_cost(sequence, pos, key)
                        if gain > 0:
                            alternatives.append((-gain, delay, target, pos))
                for _, _, target, pos in sorted(alternatives)[:8]:
                    if report['graphEvaluations'] >= evaluation_budget:
                        break
                    other_chain = graph.chains[target]
                    graph.chains[res] = shorter
                    graph.chains[target] = other_chain[:pos] + [key] + other_chain[pos:]
                    graph.assigned[key] = target
                    if evaluate():
                        report['acceptedMoves'] += 1
                        break
                    graph.chains[res], graph.chains[target] = chain, other_chain
                    graph.assigned[key] = res
        if report['acceptedMoves'] == accepted:
            break
