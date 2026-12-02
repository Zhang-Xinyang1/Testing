"""Reassign multiple CP operations atomically on the decoded route graph."""
import math
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from itertools import groupby, islice
from typing import NamedTuple

from changeovers import CHANGE_TYPES
from cp_reassignment import DAY_MS, ScheduleGraph, _wip_protection
from schedule_ranking import graph_rank, overall_mode


MAX_GRAPH_NODE_VISITS = 6_000_000
MAX_RANKING_NODE_VISITS = 2_000_000
MAX_SLOT_CHECKS = 16_000


class Transfer(NamedTuple):
    source: int
    start: int
    keys: tuple
    target: int
    position: int


class Option(NamedTuple):
    move: Transfer
    gain: int
    distance: float


class ExchangeNeighborhood:
    def __init__(self, graph):
        self.graph = graph
        self.chains = graph.chains[:len(graph.machines)]
        self.operations = graph.operations
        self.times = [[self.operations[key].task['blockStart'] for key in chain] for chain in self.chains]
        self.allowed, self.ready, self.deadline = {}, {}, {}
        for lot, route in graph.lot_routes:
            ready = max(graph.start, graph.release[route[0]])
            for index, key in enumerate(route):
                op = self.operations[key]
                if op.kind == 'cp':
                    self.allowed[key] = set(lot['allowedTypes'])
                    self.ready[key] = ready
                    following = self.operations[route[index + 1]].task if index + 1 < len(route) else None
                    self.deadline[key] = following.get('blockStart', following['start']) if following else lot['complete']
                ready = op.task['release'] if op.kind == 'bake' else op.task['end']
        self.original_changes = [self.changes(idx, chain) for idx, chain in enumerate(self.chains)]
        self.blocks, self.positions, self.groups = [], {}, defaultdict(list)
        self.destinations = {}
        self.options = defaultdict(list)
        self.slot_checks = 0
        states = defaultdict(list)
        for source, chain in enumerate(self.chains):
            for pos, key in enumerate(chain):
                self.positions[key] = pos
                if pos == len(chain) - 1 or self.operations[chain[pos + 1]].state != self.operations[key].state:
                    states[source, self.operations[key].state].append(pos + 1)
        for source, chain in enumerate(self.chains):
            if source in graph.locked_cp:
                continue
            runs = [tuple(run) for _, run in groupby(chain, key=lambda key: self.operations[key].state)]
            for run in runs:
                groups = [(key,) for key in run]
                if 2 <= len(run) <= 6:
                    groups.append(run)
                for keys in groups:
                    targets = self.targets(source, keys)
                    if not targets:
                        continue
                    pos = self.positions[keys[0]]
                    self.blocks.append((keys, source, pos))
                    self.groups[source, pos].append(keys)
                    self.destinations[keys] = targets
        for keys, source, pos in self.blocks:
            if self.slot_checks >= MAX_SLOT_CHECKS:
                break
            first = self.operations[keys[0]]
            at = first.task['blockStart']
            if at > graph.cutoff + 2 * DAY_MS:
                continue
            chain = self.chains[source]
            keep = chain[:pos] + chain[pos + len(keys):]
            removal = graph.insertion_cost(keep, pos, keys[0], source)
            options = []
            for target in sorted(self.destinations[keys]):
                nearby = bisect_left(self.times[target], at)
                matching = states[target, first.state]
                slots = set(sorted(matching, key=lambda j: abs(self.anchor(target, j) - at))[:2])
                slots.update(range(max(0, nearby - 1), min(len(self.chains[target]), nearby + 1) + 1))
                for dest_pos in sorted(slots):
                    if self.slot_checks >= MAX_SLOT_CHECKS:
                        break
                    self.slot_checks += 1
                    option = self.option(keys, source, pos, target, dest_pos, removal)
                    if option:
                        options.append(option)
            self.options[keys] = sorted(options, key=self.rank)[:8]

    def targets(self, source, keys):
        graph = self.graph
        recipe, card = self.operations[keys[0]].state
        if not recipe or card not in graph.ctx['recipeCards'].get(recipe, ()):
            return frozenset()
        allowed = set.intersection(*(self.allowed[key] for key in keys))
        return frozenset(idx for idx, dest in enumerate(graph.machines)
                         if dest['type'] != graph.machines[source]['type'] and dest['type'] in allowed
                         and dest['available'] and idx not in graph.locked_cp and (dest['id'], recipe) not in graph.banned
                         and graph.card_allowed(card, idx))

    def anchor(self, target, pos):
        if pos:
            return self.operations[self.chains[target][pos - 1]].task['end']
        return self.graph.start

    def option(self, keys, source, pos, target, dest_pos, removal):
        first = self.operations[keys[0]]
        at = first.task['blockStart']
        anchor = self.anchor(target, dest_pos)
        previous = self.operations[self.chains[target][dest_pos - 1]].state if dest_pos else (
            self.graph.machines[target]['initialRecipe'], self.graph.machines[target]['initialCard'])
        recipe_ms, card_ms = self.graph.setup(previous, first.state)[1:]
        duration = sum(self.operations[key].processing for key in keys) + recipe_ms + card_ms
        start = self.graph.gap(self.graph.machines[target]['_blocks'], max(anchor, self.ready[keys[0]]), duration, True)
        distance = abs(start - at)
        if distance > 7 * DAY_MS:
            return None
        gain = removal - self.graph.insertion_cost(self.chains[target], dest_pos, keys[0], target)
        return Option(Transfer(source, pos, keys, target, dest_pos), gain, distance)

    @staticmethod
    def rank(option):
        return -option.gain, option.distance, option.move

    def replacements(self):
        """Replace a nearby flexible block, then transfer the displaced work too."""
        for keys, source, pos in self.blocks:
            at = self.operations[keys[0]].task['blockStart']
            for target in sorted(self.destinations[keys]):
                near = bisect_left(self.times[target], at)
                for slot in range(max(0, near - 3), min(len(self.chains[target]), near + 3)):
                    distance = abs(self.times[target][slot] - at)
                    if distance > 4 * DAY_MS:
                        continue
                    for victim in self.groups.get((target, slot), ()):
                        first = Transfer(source, pos, keys, target, slot)
                        if source in self.destinations[victim]:
                            second = Transfer(target, slot, victim, source, pos)
                            yield (first, second), distance, 'swap'
                        for second in self.options[victim][:3]:
                            yield (first, second.move), distance + second.distance, 'ejection'

    def linked(self):
        outgoing = defaultdict(list)
        for values in self.options.values():
            for option in values[:2]:
                outgoing[option.move.source].append(option)
        ordered = sorted((option for options in outgoing.values() for option in options), key=self.rank)
        for first in ordered:
            move = first.move
            at = self.times[move.source][move.start]
            pool = outgoing[move.source] + outgoing[move.target]
            nearby = [second for second in pool if not set(move.keys).intersection(second.move.keys)
                      and abs(self.times[second.move.source][second.move.start] - at) <= 3 * DAY_MS]
            for second in sorted(nearby, key=self.rank)[:6]:
                yield (move, second.move), first.distance + second.distance, 'linked'
        for index, first in enumerate(ordered[:32]):
            for second in ordered[index + 1:32]:
                if not set(first.move.keys).intersection(second.move.keys):
                    yield (first.move, second.move), first.distance + second.distance, 'combined'

    def consolidate(self):
        """Combine work in different runs into one destination setup."""
        groups = defaultdict(list)
        for keys, source, pos in self.blocks:
            node = self.operations[keys[0]]
            if node.task['start'] < self.graph.cutoff + DAY_MS:
                groups[node.state].append((node.task['blockStart'], keys, source, pos))
        for blocks in groups.values():
            blocks.sort()
            for index, (at, keys, source, pos) in enumerate(blocks):
                for next_index in range(index + 1, min(index + 7, len(blocks))):
                    later, other, other_source, other_pos = blocks[next_index]
                    if later - at > 3 * DAY_MS:
                        break
                    if source == other_source and abs(pos - other_pos) <= max(len(keys), len(other)):
                        continue
                    common = self.destinations[keys] & self.destinations[other]
                    for target in sorted(common):
                        nearest = bisect_left(self.times[target], later)
                        for slot in range(max(0, nearest - 1), min(len(self.chains[target]), nearest + 1) + 1):
                            first = Transfer(source, pos, keys, target, slot)
                            second = Transfer(other_source, other_pos, other, target, slot)
                            yield (first, second), abs(self.anchor(target, slot) - later) + later - at, 'campaign'
                            if next_index + 1 < len(blocks):
                                last_at, rest, rest_source, rest_pos = blocks[next_index + 1]
                                if (rest_source not in (source, other_source) and last_at - at < 3 * DAY_MS
                                        and target in self.destinations[rest]):
                                    third = Transfer(rest_source, rest_pos, rest, target, slot)
                                    yield (first, second, third), abs(self.anchor(target, slot) - last_at) + last_at - at, 'campaign'

    def edit(self, moves):
        removed, placed = defaultdict(set), defaultdict(lambda: defaultdict(list))
        for move in moves:
            removed[move.source].update(move.keys)
            placed[move.target][move.position].append(move.keys)
        edits = {}
        for idx in removed.keys() | placed.keys():
            chain = self.chains[idx]
            edited = []
            insertions, removals = placed[idx], removed[idx]
            for pos, key in enumerate(chain):
                incoming = insertions.get(pos)
                if incoming:
                    edited.extend(self.order_incoming(incoming))
                if key not in removals:
                    edited.append(key)
            if len(chain) in insertions:
                edited.extend(self.order_incoming(insertions[len(chain)]))
            edits[idx] = edited
        return edits

    def order_incoming(self, blocks):
        for block in sorted(blocks, key=lambda keys: (self.operations[keys[0]].task['blockStart'], keys)):
            yield from block

    def candidates(self, generation_budget, report):
        started = time.perf_counter()
        seen = set()
        buckets = defaultdict(list)
        aggregate = overall_mode(self.graph.ctx.get('options', {}))
        for generator in (self.replacements(), self.linked(), self.consolidate()):
            for moves, distance, kind in islice(generator, generation_budget // 3):
                report['generatedCombinations'] += 1
                key = tuple(sorted(moves))
                if key in seen:
                    continue
                seen.add(key)
                edits = self.edit(key)
                gain = sum(self.original_changes[idx] - self.changes(idx, chain) for idx, chain in edits.items())
                if gain >= 0 or aggregate:
                    risk = self.calendar_penalty(edits, key)
                    buckets[kind].append((risk > 0, -gain, risk, distance, key))
        report['rankedCombinations'] = sum(map(len, buckets.values()))
        report['rankedByType'] = {kind: len(values) for kind, values in buckets.items()}
        ordered = [iter(sorted(buckets[kind])) for kind in ('swap', 'ejection', 'linked', 'combined', 'campaign')]
        report['rankingMs'] = round(1000 * (time.perf_counter() - started), 2)
        while ordered:
            active = []
            for options in ordered:
                candidate = next(options, None)
                if candidate is not None:
                    yield candidate[-1]
                    active.append(options)
            ordered = active

    def changes(self, idx, chain):
        changes = sum(self.operations[left].state != self.operations[right].state
                      for left, right in zip(chain, chain[1:]))
        anchor = self.graph.cp_anchors.get(idx)
        if anchor and chain:
            changes += self.graph.setup(anchor[1], self.operations[chain[0]].state)[0] in CHANGE_TYPES
        return changes

    def calendar_penalty(self, edits, moves):
        """Rank by how well the compound move fits the incumbent route and resource slots."""
        graph = self.graph
        incoming = {key for move in moves for key in move.keys}
        penalty = 0
        for idx, chain in edits.items():
            machine = graph.machines[idx]
            anchor = graph.cp_anchors.get(idx)
            end, previous = anchor or (graph.start, (machine['initialRecipe'], machine['initialCard']))
            for pos, key in enumerate(chain):
                op = self.operations[key]
                empty = anchor is None and pos == 0 and graph.initial_empty[machine['id']]
                _, recipe_ms, card_ms = graph.setup(previous, op.state, empty)
                duration = recipe_ms + card_ms + op.processing
                if key in incoming:
                    begin = graph.gap(machine['_blocks'], max(end, self.ready[key]), duration, True)
                    end = begin + duration
                    penalty += max(0, end - self.deadline[key])
                elif op.task['fromRecipe'] == previous[0] and op.task['fromCard'] == previous[1]:
                    penalty += max(0, end - op.task['blockStart'])
                    end = op.task['end']
                else:
                    begin = graph.gap(machine['_blocks'], max(end, self.ready[key]), duration, True)
                    penalty += max(0, begin + duration - op.task['end'])
                    end = op.task['end']
                previous = op.state
        return penalty


def exchange_cp(ctx, gap, *, evaluation_budget=1600):
    """Only apply a complete exchange that protects every named product and boundary."""
    started = time.perf_counter()
    report = {'graphEvaluations': 0, 'generatedCombinations': 0, 'rankedCombinations': 0,
              'acceptedCombinations': 0, 'protectedImprovements': 0, 'applied': False, 'rejected': {}}
    if not ctx['lots'] or any(not math.isfinite(lot['complete']) or not lot['routeTasks'] for lot in ctx['lots']):
        return dict(report, skipReason='incomplete-route')
    locked, anchors, protection = _wip_protection(ctx)
    if protection['unsupported']:
        return dict(report, skipReason='unresolved-wip', wipProtection=protection)
    graph = ScheduleGraph(ctx, gap, locked, anchors)
    credited, monthly, whole, last_end = graph.original_score()
    horizon = max([last_end] + [op.task['end'] for op in graph.operations])
    report['before'] = _metrics(credited, monthly, whole, last_end, horizon)
    report['after'] = dict(report['before'])
    unchanged = graph.calculate()
    report['calibrationEvaluations'] = 1
    if unchanged is None:
        return dict(report, skipReason='reference-graph-infeasible', runtimeMs=_elapsed(started))
    original_graph_end = max(unchanged.end[route[-1]] for _, route in graph.lot_routes)
    report['referenceGraph'] = _metrics(unchanged.completed, unchanged.monthly, unchanged.whole,
                                        original_graph_end, unchanged.span)
    if report['referenceGraph'] != report['before'] or unchanged.completed != credited:
        return dict(report, skipReason='reference-graph-mismatch', runtimeMs=_elapsed(started))
    original_lots = {lot['key']: lot['complete'] for lot, _ in graph.lot_routes}
    aggregate = overall_mode(ctx.get('options', {}))
    baseline_rank = graph_rank(graph, unchanged) if aggregate else None
    evaluation_budget = min(evaluation_budget, MAX_GRAPH_NODE_VISITS // max(1, len(graph.operations)))
    longest = max((len(line) for line in graph.chains[:len(graph.machines)]), default=0)
    generation_budget = min(18_000, max(750, evaluation_budget * 8), MAX_RANKING_NODE_VISITS // max(1, 4 * longest))
    report.update(evaluationBudget=evaluation_budget, generationBudget=generation_budget)
    rejected = Counter()
    best = None
    catalog_start = time.perf_counter()
    neighborhood = ExchangeNeighborhood(graph)
    report.update(slotChecks=neighborhood.slot_checks,
                  catalogMs=round(1000 * (time.perf_counter() - catalog_start), 2),
                  eligibleOperations=len({key for keys, _, _ in neighborhood.blocks for key in keys}))
    if not neighborhood.blocks:
        report['skipReason'] = 'no-eligible-transfers'
    for moves in islice(neighborhood.candidates(generation_budget, report), evaluation_budget):
        edits = neighborhood.edit(moves)
        _stage(graph, edits, moves)
        candidate = graph.calculate()
        report['graphEvaluations'] += 1
        _stage(graph, {idx: neighborhood.chains[idx] for idx in edits}, moves, restore=True)
        if candidate is None:
            rejected['frozen-predecessor' if graph.fixed_predecessor_conflict else 'cyclic'] += 1
            continue
        end = max(candidate.end[route[-1]] for _, route in graph.lot_routes)
        if aggregate:
            score = graph_rank(graph, candidate)
            if score <= baseline_rank:
                rejected['overall-objective'] += 1
            else:
                report['protectedImprovements'] += 1
                if best is None or score > best[0]:
                    best = score, candidate, end, edits, moves
                    report['winningEvaluation'] = report['graphEvaluations']
            continue
        if any(candidate.completed[ppn] < wafers for ppn, wafers in credited.items()):
            rejected['product-delivery'] += 1
        elif candidate.monthly > monthly or candidate.whole > whole:
            rejected['changeovers'] += 1
        elif end > last_end or candidate.span > horizon:
            rejected['end-boundary'] += 1
        elif candidate.completed == credited and candidate.monthly == monthly and candidate.whole == whole:
            rejected['no-improvement'] += 1
        else:
            report['protectedImprovements'] += 1
            score = (sum(candidate.completed.values()), -candidate.monthly, -candidate.whole, -end, -candidate.span)
            if best is None or score > best[0]:
                best = score, candidate, end, edits, moves
                report['winningEvaluation'] = report['graphEvaluations']
    report['rejected'] = dict(rejected)
    report['after'] = _metrics(credited, monthly, whole, last_end, horizon)
    report['wipProtection'] = protection if ctx['wip'] else None
    if best is not None:
        _, winner, end, edits, moves = best
        _stage(graph, edits, moves)
        operations = graph.apply(winner)
        entries, exits = [], []
        for lot, _ in graph.lot_routes:
            previous = original_lots[lot['key']]
            if (lot['complete'] < graph.cutoff) != (previous < graph.cutoff):
                group = entries if lot['complete'] < graph.cutoff else exits
                group.append({'lotKey': lot['key'], 'lotId': lot['id'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                              'oldComplete': previous, 'complete': lot['complete']})
        report.update(applied=True, acceptedCombinations=1, movedOperations=[move for move in operations if 'fromType' in move],
                      newMonthLots=entries, lostMonthLots=exits, deliveryGainsByPpn=dict(winner.completed - credited),
                      after=_metrics(winner.completed, winner.monthly, winner.whole, end, winner.span),
                      monthEndBacklog=_month_end_backlog(graph))
    elif 'skipReason' not in report:
        report['skipReason'] = 'no-protected-improvement'
    report['runtimeMs'] = _elapsed(started)
    return report


def _stage(graph, edits, moves, *, restore=False):
    for idx, chain in edits.items():
        graph.chains[idx] = chain
    for move in moves:
        for key in move.keys:
            graph.assigned[key] = move.source if restore else move.target


def _month_end_backlog(graph):
    rows = []
    for lot, route in graph.lot_routes:
        if lot['complete'] < graph.cutoff:
            continue
        ready = graph.release[route[0]]
        for task, key in zip(lot['routeTasks'], route):
            if task['end'] < graph.cutoff:
                ready = task['end']
                continue
            resource_id = graph.assigned[key]
            resource = graph.resources[resource_id] if resource_id is not None else None
            prepare = task.get('blockStart', task['start'])
            if ready >= graph.cutoff:
                status = 'route-not-ready'
            elif task['end'] == graph.cutoff:
                status = 'completed-at-cutoff'
            elif prepare >= graph.cutoff:
                fixed = resource and any(begin <= graph.cutoff < end for begin, end in resource['_blocks'])
                status = 'resource-calendar-blocked' if fixed else 'waiting-for-resource-or-dispatch'
            elif task['start'] >= graph.cutoff:
                status = 'preparation-in-progress'
            else:
                status = 'operation-in-progress'
            rows.append({'lotId': lot['id'], 'lotKey': lot['key'], 'ppn': lot['prod'], 'wafer': lot['wafer'],
                         'step': task['step'], 'opIndex': task['opIndex'], 'status': status, 'ready': ready,
                         'resource': resource['id'] if resource else None, 'type': task.get('type'),
                         'start': task['start'], 'end': task['end']})
            break
    return rows


def _metrics(completed, monthly, whole, end, horizon):
    return {'completedWafers': sum(completed.values()), 'changeovers': monthly,
            'wholeScheduleChangeovers': whole, 'lastLotEnd': end, 'occupiedThrough': horizon}


def _elapsed(started):
    return round(1000 * (time.perf_counter() - started), 2)
