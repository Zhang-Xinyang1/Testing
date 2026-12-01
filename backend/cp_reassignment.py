"""Bounded CP sequence search on an already decoded schedule."""
import math
from collections import Counter, deque
from functools import lru_cache
from typing import NamedTuple

from changeovers import CHANGE_TYPES, transition
from input_rules import parse_datetime

MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS
MAX_EVALUATIONS = 320
MAX_NODE_VISITS = 1_000_000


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
    def __init__(self, ctx, gap):
        self.ctx = ctx
        self.gap = gap
        self.start, self.cutoff = ctx['start'], ctx['monthEnd']
        self.machines = ctx['machines']
        self.resources = self.machines + ctx['chambers']
        self.initial_empty = {e['id']: e.get('cardEmpty', False) for e in ctx['data'].get('eqp', ())}
        self.banned = {(str(r['eqp']), str(r['recipe'])) for r in ctx['data'].get('constraints', ())}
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
                    ready = max(self.start, parse_datetime(lot['release']).timestamp() * 1000)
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
        monthly = whole = 0
        for machine in self.machines:
            for task in machine['tasks'][1:]:
                if task['setupCategory'] in CHANGE_TYPES:
                    monthly += task['start'] < self.cutoff
                    whole += 1
        span = max([self.start] + [lot['complete'] for lot, _ in self.lot_routes])
        return completions, monthly, whole, span

    def calculate(self):
        count = len(self.operations)
        remaining = self.indegree.copy()
        following = [-1] * count
        preparation = [None] * count
        changes = [False] * count
        for res, sequence in enumerate(self.chains):
            if not sequence:
                continue
            for left, right in zip(sequence, sequence[1:]):
                following[left] = right
                remaining[right] += 1
            if res < len(self.machines):
                machine = self.machines[res]
                prior = (machine['initialRecipe'], machine['initialCard'])
                for index, key in enumerate(sequence):
                    state = self.operations[key].state
                    prep = self.setup(prior, state, index == 0 and self.initial_empty[machine['id']])
                    preparation[key] = (prior, *prep)
                    changes[key] = index > 0 and prep[0] in CHANGE_TYPES
                    prior = state
        ready = self.release.copy()
        begin, end = [0] * count, [0] * count
        queue = deque(index for index, indegree in enumerate(remaining) if not indegree)
        seen = monthly = 0
        while queue:
            key = queue.popleft()
            seen += 1
            op = self.operations[key]
            res = self.assigned[key]
            prep = preparation[key]
            setup_ms = prep[2] + prep[3] if prep else 0
            at = ready[key]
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
        return LocalSchedule(begin, end, preparation, completed, monthly, sum(changes), horizon)

    def insertion_cost(self, chain, pos, key):
        def edge(left, right):
            return (left is not None and right is not None and
                    self.setup(self.operations[left].state, self.operations[right].state)[0] in CHANGE_TYPES)

        previous = chain[pos - 1] if pos else None
        following = chain[pos] if pos < len(chain) else None
        return edge(previous, key) + edge(key, following) - edge(previous, following)

    def apply(self, solution):
        moves = []
        for index, op in enumerate(self.operations):
            task = op.task
            begin, end = solution.begin[index], solution.end[index]
            if op.kind == 'cp':
                machine = self.resources[self.assigned[index]]
                prior, category, recipe_ms, card_ms = solution.prep[index]
                start = begin + recipe_ms + card_ms
                if task['machine'] != machine['id'] or task['start'] != start or task['end'] != end:
                    moves.append({
                        'lotKey': task['lotKey'], 'lotId': task['lotId'], 'ppn': task['prod'], 'step': task['step'],
                        'opIndex': task['opIndex'], 'fromMachine': task['machine'], 'toMachine': machine['id'],
                        'originalStart': task['start'], 'originalEnd': task['end'], 'start': start, 'end': end,
                    })
                task.update(machine=machine['id'], eqp=machine['id'], start=start, end=end, blockStart=begin,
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
            ready = max(self.start, parse_datetime(lot['release']).timestamp() * 1000)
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
            tasks = [self.operations[key].task for key in self.chains[index]]
            resource['free'] = tasks[-1]['end'] if tasks else self.start
            if index >= len(self.machines):
                resource['batches'] = tasks
                continue
            resource.update(tasks=tasks, intervals=[[t['blockStart'], t['end']] for t in tasks],
                            prodMs=sum(t['duration'] for t in tasks), setupMs=sum(t['setup'] for t in tasks),
                            setupCount=sum(t['card'] != t['fromCard'] for t in tasks),
                            recipe=tasks[-1]['recipe'] if tasks else resource['initialRecipe'],
                            card=tasks[-1]['card'] if tasks else resource['initialCard'],
                            empty=not tasks and self.initial_empty[resource['id']],
                            lastKind='production' if tasks else 'initial',
                            cardUpdatedAt=tasks[-1]['end'] if tasks else self.start - 1)
        return moves


def reassign_cp(ctx, gap):
    report = {'graphEvaluations': 0, 'validGraphEvaluations': 0, 'cyclesRejected': 0, 'acceptedMoves': 0,
              'monthlySavings': 0, 'wholeScheduleSavings': 0, 'completedWaferGain': 0, 'applied': False, 'moves': []}
    if ctx['wip']:
        return dict(report, skipReason='wip')
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route')
    graph = ScheduleGraph(ctx, gap)
    original_completed, original_monthly, original_whole, original_span = graph.original_score()
    report['before'] = {'completedWafers': sum(original_completed.values()), 'changeovers': original_monthly,
                        'wholeScheduleChangeovers': original_whole}
    completed, monthly, whole = original_completed, original_monthly, original_whole
    wafer_count = sum(completed.values())
    solution = None
    evaluation_budget = min(MAX_EVALUATIONS, MAX_NODE_VISITS // max(1, len(graph.operations)))

    def evaluate():
        nonlocal completed, monthly, whole, solution, wafer_count
        report['graphEvaluations'] += 1
        candidate = graph.calculate()
        if candidate is None:
            report['cyclesRejected'] += 1
            return False
        report['validGraphEvaluations'] += 1
        if (candidate.monthly > monthly or candidate.whole > whole or
                any(candidate.completed[ppn] < q for ppn, q in completed.items()) or
                any(candidate.end[route[-1]] > original_span for _, route in graph.lot_routes)):
            return False
        count = sum(candidate.completed.values())
        if candidate.monthly == monthly and count <= wafer_count:
            return False
        solution = candidate
        completed, monthly, whole = candidate.completed, candidate.monthly, candidate.whole
        wafer_count = count
        return True

    if evaluation_budget:
        report['earlierScheduleAccepted'] = evaluate()
    for _ in range(3):
        accepted = report['acceptedMoves']
        for res in range(len(graph.machines)):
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
                for target, dest in enumerate(graph.machines):
                    if (target == res or dest['type'] != machine['type'] or not dest['available']
                            or (dest['id'], node.state[0]) in graph.banned):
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
    if solution is not None:
        report.update(applied=True, monthlySavings=original_monthly - monthly, wholeScheduleSavings=original_whole - whole,
                      completedWaferGain=sum(completed.values()) - sum(original_completed.values()),
                      horizonEnd=solution.span, moves=graph.apply(solution))
    return report
