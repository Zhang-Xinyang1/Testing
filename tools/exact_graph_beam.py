"""Search and independently check multiple CP insertions from a supplied schedule."""

import argparse
from collections import Counter
from dataclasses import dataclass
from functools import partial
from itertools import islice, zip_longest
import json
from math import isfinite
from pathlib import Path
import sys
from time import monotonic, sleep

import psutil

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'backend'))

from cp_reassignment import ScheduleGraph, _wip_protection
from changeovers import CHANGE_TYPES
from diagnostics import inspect_run
from exact_incumbents import load_archived_incumbent
from input_rules import flow_product, resolve_wip, row_key
from optimizer import overall_objective
from platforms import normalize_platforms
from run_exact_experiment import (SCENARIOS, current_version, file_sha256, rank, read_json,
                                  reference_summary, schedule_signature, verify_schedule, work_root,
                                  write_gzip, write_json)
from scheduler import MIN, gap, groups, input_fingerprint, parse_date


@dataclass
class State:
    chains: list
    assigned: list
    operations: list
    witness: object
    lateness: tuple
    priority: tuple
    score: tuple
    lineage: tuple
    signature: tuple


class Probe:
    def __init__(self, data, hint, window, spread_late=False, prefer_upstream=False,
                 reduce_changeovers=False, protect_closing_slack=False, focus_lot=None):
        context = dict(hint, data=data)
        frozen, anchors, wip = _wip_protection(context)
        if wip['unsupported']:
            raise ValueError('Fixed WIP cannot be reconciled with the archive')
        self.graph = ScheduleGraph(context, gap, frozen, anchors)
        self.base_chains = [chain.copy() for chain in self.graph.chains]
        self.base_cards = [op.state for op in self.graph.operations]
        self.routes = {lot['key']: route for lot, route in self.graph.lot_routes}
        self.lots = {lot['key']: lot for lot, _ in self.graph.lot_routes}
        self.end_nodes = [(lot['key'], lot['wafer'], route[-1]) for lot, route in self.graph.lot_routes]
        self.cards = {row['recipe']: row['cards'] for row in data['recipes']}
        self.allowed = {key: groups(lot['platform']) for key, lot in self.lots.items()}
        self.target = sum(lot['wafer'] for lot in self.lots.values())
        self.decision = {}
        for key, route in self.routes.items():
            for i, op in enumerate(route):
                if self.graph.operations[op].kind == 'cp':
                    self.decision[op] = (key, i)
        self.focus_lot = focus_lot
        self.focus_bake = {}
        if focus_lot is not None:
            if focus_lot not in self.routes:
                raise ValueError('Focus Lot has no complete route in the verified archive')
            use = Counter(op for route in self.routes.values() for op in route)
            self.focus_bake = {op: i for i, op in enumerate(self.routes[focus_lot])
                               if self.graph.operations[op].kind == 'bake' and use[op] == 1}
        self.source_monthly_lots = {lot['key'] for lot in self.lots.values() if lot['complete'] < self.graph.cutoff}
        self.source_wafers = hint['metrics']['completedWafers']
        self.window = window
        self.spread_late = spread_late
        self.prefer_upstream = prefer_upstream
        self.reduce_changeovers = reduce_changeovers
        self.protect_closing_slack = protect_closing_slack
        self.stats = Counter()
        self.depth = Counter()
        self.mark = set()
        self.started = monotonic()
        self.deadline = self.started + window

    def evaluate(self, witness):
        late = tuple(sorted(((key, witness.end[node] - self.graph.cutoff + 1)
                             for key, _, node in self.end_nodes
                             if witness.end[node] >= self.graph.cutoff),
                            key=lambda row: (-row[1], row[0])))
        if len(late) == 0:
            score = (self.target, -witness.monthly, -witness.whole, -witness.span)
            priority = score[0], 0, 0, 0, *score[1:]
        else:
            misses = sum(self.lots[key]['wafer'] for key, _ in late)
            score = (self.target - misses, -witness.monthly, -witness.whole, -witness.span)
            priority = (score[0], -len(late), -late[0][1],
                        -sum(tardiness for _, tardiness in late), *score[1:])
        if self.focus_lot is not None:
            focus_delay = max(0, witness.end[self.routes[self.focus_lot][-1]] - self.graph.cutoff + 1)
            priority = (focus_delay == 0, -focus_delay, *priority)
        return late, priority, score

    def capture(self, witness, appraisal, lineage):
        graph = self.graph
        late, priority, score = appraisal
        resources = graph.chains if self.focus_lot is not None else graph.chains[:len(graph.machines)]
        changed_chains = tuple((i, tuple(chain)) for i, chain in enumerate(resources)
                               if chain != self.base_chains[i])
        changed_cards = tuple((i, graph.operations[i].state[1]) for i in self.decision
                              if graph.operations[i].state != self.base_cards[i])
        return State([chain.copy() for chain in graph.chains], graph.assigned.copy(),
                     graph.operations.copy(), witness, late, priority, score, lineage,
                     (changed_chains, changed_cards))

    def install(self, state):
        self.graph.chains = [chain.copy() for chain in state.chains]
        self.graph.assigned = state.assigned.copy()
        self.graph.operations = state.operations.copy()

    def target_ops(self, state):
        if self.focus_lot is not None:
            route = self.routes[self.focus_lot]
            candidates = [op for op in route if op in self.focus_bake or
                          (op in self.decision and state.assigned[op] not in self.graph.locked_cp)]
            # Make room in the beam to recover incumbents pushed past cutoff by a focused insertion.
            displaced = [(key, delay) for key, delay in state.lateness if key in self.source_monthly_lots
                         and key != self.focus_lot]
            for key, _ in sorted(displaced, key=lambda item: item[1] / self.lots[item[0]]['wafer'])[:2]:
                last = next((op for op in reversed(self.routes[key]) if op in self.decision
                             and state.assigned[op] not in self.graph.locked_cp), None)
                if last is not None:
                    candidates.append(last)
            return candidates
        if self.reduce_changeovers and not state.lateness:
            return self.changeover_ops(state)
        witness = state.witness
        lot_order = [key for key, _ in state.lateness[:3]]
        if self.spread_late:
            near = [key for key, _ in reversed(state.lateness)]
            large = sorted(near, key=lambda key: self.lots[key]['wafer'], reverse=True)
            lot_order = list(dict.fromkeys([*near[:2], *large[:2], *lot_order]))[:5]
        targets = []
        for lot_key in lot_order:
            route = self.routes[lot_key]
            cp = [op for op in route if op in self.decision and state.assigned[op] not in self.graph.locked_cp]
            if not cp:
                continue
            options = [cp[-1]]
            waiting = []
            for i, op in enumerate(route):
                if op in cp:
                    ready = witness.end[route[i - 1]] if i else self.graph.release[op]
                    waiting.append((witness.begin[op] - ready, op))
            by_wait = [op for _, op in sorted(waiting, reverse=True)[:2]]
            if self.prefer_upstream:
                options = [*by_wait, *options]
            else:
                options.extend(by_wait)
            for op in cp[-2:]:
                chain = state.chains[state.assigned[op]]
                index = chain.index(op)
                for blocker in reversed(chain[max(0, index - 2):index]):
                    options.append(blocker)
            if len(cp) > 1:
                options.append(cp[-2])
            targets.append(list(dict.fromkeys(options)) if self.spread_late else options)
        if self.spread_late:
            return list(dict.fromkeys(op for group in zip_longest(*targets) for op in group
                                      if op is not None))
        return list(dict.fromkeys(op for options in targets for op in options))

    def changeover_ops(self, state):
        graph = self.graph
        nominated = []

        def changes(left, right):
            return int(left is not None and right is not None
                       and graph.setup(left, right)[0] in CHANGE_TYPES)

        for resource, chain in enumerate(state.chains[:len(graph.machines)]):
            if resource in graph.locked_cp:
                continue
            anchor = graph.cp_anchors.get(resource)
            previous = anchor[1] if anchor else None
            for position, operation in enumerate(chain):
                current = state.operations[operation].state
                following = (state.operations[chain[position+1]].state
                             if position + 1 < len(chain) else None)
                if ((previous is not None and previous != current)
                        or (following is not None and following != current)):
                    saving = changes(previous, current) + changes(current, following) - changes(previous, following)
                    lot, _ = self.decision[operation]
                    slack = graph.cutoff - state.witness.end[self.routes[lot][-1]]
                    priority = saving, slack, -state.witness.begin[operation]
                    nominated.append((priority, resource, operation))
                previous = current
        nominated.sort(reverse=True)
        # Keep some room for other machines when the highest-priority
        # boundaries all occur on the same resource.
        best_per_machine = {}
        for _, machine, op in nominated:
            best_per_machine.setdefault(machine, op)
        return list(dict.fromkeys([*(op for _, _, op in nominated[:4]),
                                   *best_per_machine.values(), *(op for _, _, op in nominated)]))

    def next_beam(self, heads, extras, width):
        if self.focus_lot is not None and len(heads) > width:
            focused = heads[:max(1, width // 2)]
            protection = sorted([*heads, *extras], key=lambda row: (row.score[0], row.priority), reverse=True)
            signatures = {row.signature for row in focused}
            focused.extend(row for row in protection if row.signature not in signatures)
            return focused[:width]
        if not self.spread_late or len(heads) <= width:
            return [*heads, *extras][:width]
        major = width * 2 // 3
        beam = heads[:major]
        counts = {len(row.lateness) for row in beam}
        for row in heads[major:]:
            count = len(row.lateness)
            if count not in counts:
                beam.append(row)
                counts.add(count)
                if len(beam) == width:
                    return beam
        signatures = {row.signature for row in beam}
        beam.extend(row for row in heads[major:] if row.signature not in signatures)
        return beam[:width]

    def placements(self, state, operation, cap):
        if operation in self.focus_bake:
            yield from self.bake_placements(state, operation, cap)
            return
        graph = self.graph
        self.install(state)
        old_machine = graph.assigned[operation]
        old_position = graph.chains[old_machine].index(operation)
        changed = graph.operations[operation]
        recipe, old_card = changed.state
        lot, route_position = self.decision[operation]
        route = self.routes[lot]
        ready = state.witness.end[route[route_position - 1]] if route_position else graph.release[operation]
        downstream = state.witness.end[route[-1]] - state.witness.end[operation]
        wanted_end = graph.cutoff - downstream - 1
        graph.chains[old_machine].pop(old_position)
        removal = (graph.insertion_cost(graph.chains[old_machine], old_position, operation, old_machine)
                   if self.reduce_changeovers else 0)
        candidates = []
        for index, machine in enumerate(graph.machines):
            if (machine['type'] not in self.allowed[lot] or not machine['available'] or index in graph.locked_cp
                    or (machine['id'], recipe) in graph.banned):
                continue
            chain = graph.chains[index]
            anchor, initial = graph.cp_anchors.get(index, (
                graph.start, (machine['initialRecipe'], machine['initialCard'])))
            for card in self.cards[recipe]:
                if not graph.card_allowed(card, index):
                    continue
                state_to = recipe, card
                if self.reduce_changeovers:
                    graph.operations[operation] = changed._replace(state=state_to)
                for pos in range(len(chain) + 1):
                    if (index, pos, card) == (old_machine, old_position, old_card):
                        continue
                    left = chain[pos-1] if pos else None
                    right = chain[pos] if pos < len(chain) else None
                    before = graph.operations[left].state if left is not None else initial
                    previous_end = state.witness.end[left] if left is not None else anchor
                    prep = graph.setup(before, state_to, pos == 0 and index not in graph.cp_anchors
                                       and graph.initial_empty[machine['id']])
                    length = changed.processing + prep[1] + prep[2]
                    end = gap(machine['_blocks'], max(ready, previous_end), length, True) + length
                    if right is not None:
                        delta = max(0, end - state.witness.begin[right])
                        matching = graph.operations[right].state == state_to
                    else:
                        delta = 0
                        matching = False
                    # This ordering is only a nomination heuristic. Every
                    # examined move uses the real production graph below.
                    priority = end + delta * 0.45, not matching, prep[1] + prep[2]
                    if self.reduce_changeovers:
                        adds = graph.insertion_cost(chain, pos, operation, index)
                        continuing = matching or before == state_to
                        priority = adds - removal, not continuing, *priority
                    if self.protect_closing_slack:
                        closing_risk = 0
                        if right is not None:
                            right_lot, _ = self.decision[right]
                            prior_prep = state.witness.prep[right]
                            next_prep = graph.setup(state_to, graph.operations[right].state)
                            prep_delta = next_prep[1] + next_prep[2] - prior_prep[2] - prior_prep[3]
                            slack = max(0, graph.cutoff - state.witness.end[self.routes[right_lot][-1]] - 1)
                            closing_risk = max(0, delta + prep_delta - slack)
                        priority = (max(0, end - wanted_end), closing_risk, abs(wanted_end - end), *priority)
                    candidates.append((priority, index, pos, card))
        candidates.sort()
        if cap is not None:
            # Retain the strongest options overall and reserve some slots
            # for each compatible machine, including alternate platforms.
            per_machine = Counter()
            diverse = []
            for entry in candidates:
                index = entry[1]
                if per_machine[index] < 4:
                    diverse.append(entry)
                    per_machine[index] += 1
            ordered = dict.fromkeys([*candidates[:max(1, cap // 2)], *diverse, *candidates])
            candidates = list(islice(ordered, cap))
        for _, index, pos, card in candidates:
            if monotonic() >= self.deadline:
                break
            chain = graph.chains[index]
            graph.assigned[operation] = index
            graph.operations[operation] = changed._replace(state=(recipe, card))
            chain.insert(pos, operation)
            witness = graph.calculate()
            yield index, pos, card, witness
            chain.pop(pos)

    def bake_placements(self, state, operation, cap):
        graph = self.graph
        self.install(state)
        old_resource = graph.assigned[operation]
        old_position = graph.chains[old_resource].index(operation)
        graph.chains[old_resource].pop(old_position)
        route = self.routes[self.focus_lot]
        route_position = self.focus_bake[operation]
        ready = state.witness.end[route[route_position - 1]] if route_position else graph.release[operation]
        bake = graph.operations[operation]
        duration = bake.processing + bake.cooldown
        candidates = []
        for resource in range(len(graph.machines), len(graph.resources)):
            chamber = graph.resources[resource]
            if not chamber['available']:
                continue
            chain = graph.chains[resource]
            for position in range(len(chain) + 1):
                if (resource, position) == (old_resource, old_position):
                    continue
                blocked_until = graph.start
                if position:
                    previous = chain[position - 1]
                    blocked_until = state.witness.end[previous] + graph.operations[previous].cooldown
                start = gap(chamber['_blocks'], max(ready, blocked_until), duration, True)
                delay = max(0, start + duration - state.witness.begin[chain[position]]) if position < len(chain) else 0
                candidates.append((start + delay * 2, delay, resource, position))
        candidates.sort()
        per_chamber = {}
        for entry in candidates:
            per_chamber.setdefault(entry[2], entry)
        ranked = dict.fromkeys([*candidates[:max(1, cap // 2)], *per_chamber.values(), *candidates])
        for _, _, resource, position in islice(ranked, cap):
            if monotonic() >= self.deadline:
                break
            chain = graph.chains[resource]
            graph.assigned[operation] = resource
            chain.insert(position, operation)
            yield resource, position, None, graph.calculate()
            chain.pop(position)

    def search(self, width, cap, rounds):
        control = self.graph.calculate()
        if control is None:
            raise ValueError('The source archive did not produce a graph schedule')
        start = self.capture(control, self.evaluate(control), ())
        beam = [start]
        best = start
        best_due = start
        self.mark.add(start.signature)
        for depth in range(1, rounds + 1):
            incoming = {}
            for state_index, state in enumerate(beam):
                nominated = self.target_ops(state)
                if monotonic() >= self.deadline:
                    break
                op_limit = 8 if self.focus_lot or self.spread_late or self.reduce_changeovers else (5 if depth <= 2 else 4)
                for op_index, operation in enumerate(nominated[:op_limit]):
                    if monotonic() >= self.deadline:
                        break
                    choices = None if self.focus_lot is None and depth == 1 and op_index == 0 else cap
                    for machine, pos, card, witness in self.placements(state, operation, choices):
                        self.stats['evaluated'] += 1
                        self.depth[f'depth{depth}Evaluated'] += 1
                        if witness is None:
                            continue
                        self.stats['acyclic'] += 1
                        appraisal = self.evaluate(witness)
                        late, priority, score = appraisal
                        moved = state.lineage + ((operation, machine, pos, card),)
                        if self.reduce_changeovers and not late:
                            signature = (machine, self.graph.operations[operation].state)
                        else:
                            signature = tuple(sorted(key for key, _ in late))
                        bucket = incoming.get(signature, [])
                        top_due = priority > best_due.priority
                        top_rank = score > best.score
                        if not (top_due or top_rank or len(bucket) < 2 or priority > bucket[-1].priority):
                            continue
                        candidate = self.capture(witness, appraisal, moved)
                        if candidate.signature in self.mark or any(
                                candidate.signature == old.signature for old in bucket):
                            continue
                        if top_rank:
                            best = candidate
                        if top_due:
                            best_due = candidate
                        bucket.append(candidate)
                        bucket.sort(key=lambda row: row.priority, reverse=True)
                        del bucket[2:]
                        incoming[signature] = bucket
                        if len(incoming) > width * 3:
                            counts = Counter(len(key) for key in incoming)
                            weakest = min(incoming, key=lambda key: (
                                self.spread_late and counts[len(key)] == 1,
                                incoming[key][0].priority))
                            del incoming[weakest]
                        if score[0] == self.target:
                            self.stats['allMonthGraph'] += 1
                            if not self.reduce_changeovers:
                                return start, candidate, candidate, [candidate]
                        if (self.focus_lot is not None and priority[0] and score[0] > self.source_wafers):
                            self.stats['focusedMonthlyGraphGain'] += 1
                            return start, best, best_due, [candidate]
            heads = sorted((bucket[0] for bucket in incoming.values() if bucket),
                           key=lambda row: row.priority, reverse=True)
            extras = sorted((row for bucket in incoming.values() for row in bucket[1:]),
                            key=lambda row: row.priority, reverse=True)
            beam = self.next_beam(heads, extras, width)
            self.mark.update(row.signature for row in beam)
            print('layer', depth, 'tested', self.depth[f'depth{depth}Evaluated'],
                  'signatures', len(heads), 'best', best.score, 'latenessMinutes',
                  [round(delay / MIN, 3) for _, delay in best_due.lateness],
                  *(['focusedLateMinutes', round(max(0, -best_due.priority[1]) / MIN, 3)]
                    if self.focus_lot is not None else []),
                  'elapsed', round(monotonic()-self.started, 2), flush=True)
            if not beam:
                break
        return start, best, best_due, beam

    def template(self, state):
        result = {}
        for i, op in enumerate(state.operations):
            if op.kind == 'cp':
                prep = state.witness.prep[i]
                key = op.task['lotKey'], op.task['opIndex']
                result[key] = dict(machine=self.graph.machines[state.assigned[i]]['id'],
                                   start=state.witness.begin[i] + (prep[2]+prep[3] if prep else 0),
                                   card=op.state[1])
        return result

    def resource_template(self, state, hint):
        """Render the graph times as a solver order template for CP and BAKE."""
        cp_tasks, batches, lots = [], [], []
        tasks = {}
        for index, op in enumerate(state.operations):
            begin, end = state.witness.begin[index], state.witness.end[index]
            if op.kind == 'cp':
                machine = self.graph.machines[state.assigned[index]]['id']
                prep = state.witness.prep[index]
                start = begin + (prep[2] + prep[3] if prep else op.task['start'] - op.task['blockStart'])
                task = dict(op.task, machine=machine, eqp=machine, blockStart=begin, start=start, end=end,
                            card=op.state[1])
                cp_tasks.append(task)
            elif op.kind == 'bake':
                chamber = self.graph.resources[state.assigned[index]]['id']
                warmup = op.task['processStart'] - op.task['start']
                task = dict(op.task, chamber=chamber, eqp=chamber, start=begin, processStart=begin + warmup,
                            processEnd=end, release=end, end=end + op.cooldown)
                batches.append(task)
            else:
                task = dict(op.task, start=begin, end=end)
            tasks[index] = task
        for lot, route in self.graph.lot_routes:
            route_tasks = []
            for previous, op in zip(lot['routeTasks'], route):
                task = tasks[op]
                if state.operations[op].kind == 'bake':
                    task = dict(previous, chamber=task['chamber'], start=task['start'],
                                processStart=task['processStart'], end=task['release'], resourceEnd=task['end'])
                route_tasks.append(task)
            lots.append(dict(lot, routeTasks=route_tasks, complete=state.witness.end[route[-1]]))
        return dict(hint, cpTasks=cp_tasks, batches=batches, lots=lots,
                    metrics=dict(hint['metrics'], completedWafers=state.score[0], changeovers=-state.score[1]))


def _inspect_standard_input(data, digest, schedule):
    if schedule['changeovers']['inputSha256'] != digest:
        raise ValueError('Schedule does not match the normalized input')
    findings, wafers = inspect_run({'input': data, 'result': schedule})
    score = overall_objective(schedule)
    if wafers != score[0] or schedule['metrics']['unscheduledLots']:
        raise ValueError('Schedule must contain the complete routes for all eligible lots')
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in
                    (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    expected = {row_key(index): row for index, row in enumerate(data.get('lots', ()))
                if row_key(index) not in excluded}
    if Counter(lot['key'] for lot in schedule['lots']) != Counter(expected.keys()):
        raise ValueError('Schedule lot membership does not match the source input')
    flows = data.get('flows') or {}
    for lot in schedule['lots']:
        source = expected[lot['key']]
        product = flow_product(source[0], source[1], flows)
        route = flows.get(product, ())
        operations = [(task['step'], task['recipe']) for task in lot['routeTasks']]
        if lot['wafer'] != source[3] or operations != [(row[0], row[1]) for row in route]:
            raise ValueError('Schedule lot route or quantity differs from its source')
    audit = dict(score=(score[0], *(-term for term in score[1:])),
                 hardViolations=[row for row in findings if row['code'].startswith('R')],
                 businessSignature=schedule_signature(schedule))
    return audit, {'lots': schedule['lots'], 'batches': schedule['batches'], 'wip': schedule['wip']}


def _source(args):
    if args.fixtures:
        data, digest, frozen_sha, options, metrics, path = work_root(args.fixtures, args.case)
        reference = reference_summary(args.fixtures, args.case, data, digest, frozen_sha, metrics, path)
        audit_schedule = partial(verify_schedule, args.fixtures, data, digest)
    else:
        payload = read_json(args.input)
        data = normalize_platforms(payload.get('input', payload))
        data['wip'] = resolve_wip(data)
        digest = input_fingerprint(data)
        options = payload.get('options', {})
        reference = {'inputSha256': digest}
        audit_schedule = partial(_inspect_standard_input, data, digest)

    archive_record = None
    if args.archive:
        hint_path, _, archive_record = load_archived_incumbent(args.archive.resolve(), digest, args.case or 'input')
    else:
        hint_path = args.hint
    hint_payload = read_json(hint_path)
    hint = hint_payload.get('schedule', hint_payload)
    if not isinstance(hint, dict):
        raise ValueError('The supplied hint contains no schedule')
    audit, _ = audit_schedule(hint)
    if audit['hardViolations'] or (archive_record and audit['score'] != tuple(archive_record['score'])):
        raise ValueError('Initial schedule failed independent verification')
    if not args.fixtures:
        reference['score'] = audit['score']
    return data, options, reference, hint, audit, file_sha256(hint_path), audit_schedule


def _wip_at_cutoff(schedule):
    cutoff = schedule['monthEnd']
    wip = schedule['wip']
    return dict(fixedWipRows=len(wip), fixedWipEndAtOrAfterCutoff=sum(
        row.get('end') is not None and parse_date(row['end']) >= cutoff for row in wip),
        scheduledLotsAtOrAfterCutoff=sum(lot['complete'] >= cutoff for lot in schedule['lots']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument('--input', type=Path, help='standard scheduling input JSON or JSON.gz')
    inputs.add_argument('--fixtures', type=Path, help='local independent frozen acceptance root')
    hints = parser.add_mutually_exclusive_group(required=True)
    hints.add_argument('--hint', type=Path, help='path to the original independently verified schedule')
    hints.add_argument('--archive', type=Path, help='local independently verified incumbent archive')
    parser.add_argument('--case', choices=SCENARIOS)
    parser.add_argument('--out', type=Path, required=True, help='results directory outside the worktree')
    parser.add_argument('--core', type=int)
    parser.add_argument('--seconds', type=float, default=210, help='maximum graph search seconds')
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--width', type=int, default=6)
    parser.add_argument('--placements', type=int, default=260)
    parser.add_argument('--spread-late', action='store_true',
                        help='try several late lots and reserve states with different late counts')
    parser.add_argument('--prefer-upstream', action='store_true',
                        help='try the largest route waits before the terminal CP operation')
    parser.add_argument('--reduce-changeovers', action='store_true',
                        help='search production state boundaries after achieving full monthly delivery')
    parser.add_argument('--protect-closing-slack', action='store_true',
                        help='rank insertions by the target deadline and successor delivery slack')
    parser.add_argument('--focus-lot', help='try the complete route of this Lot, including its singleton BAKE batches')
    parser.add_argument('--minimum-replay-mib', type=float, default=700)
    parser.add_argument('--memory-wait-seconds', type=float, default=90)
    args = parser.parse_args()
    if bool(args.fixtures) != bool(args.case):
        parser.error('--fixtures requires --case and --case applies only to frozen fixtures')
    if not isfinite(args.seconds) or min(args.seconds, args.rounds, args.width, args.placements) <= 0:
        parser.error('graph seconds, rounds, width and placements must all be positive')
    if any(not isfinite(value) or value < 0
           for value in (args.minimum_replay_mib, args.memory_wait_seconds)):
        parser.error('memory limit and wait seconds must be finite and nonnegative')
    if args.focus_lot and args.reduce_changeovers:
        parser.error('--focus-lot targets delivery and cannot combine with --reduce-changeovers')
    args.out = args.out.resolve()
    if args.out == REPO or REPO in args.out.parents:
        parser.error('--out must be outside this worktree')
    if args.core is not None:
        psutil.Process().cpu_affinity([args.core])
    launch_at = monotonic()
    case_name = args.case or 'input'
    run = args.out / case_name
    case_out = run / 'warm'
    case_out.mkdir(parents=True)
    probe_sha = file_sha256(Path(__file__))
    version = current_version()
    data, options, reference, hint, hint_audit, hint_sha, audit_schedule = _source(args)
    probe = Probe(data, hint, args.seconds, args.spread_late, args.prefer_upstream,
                  args.reduce_changeovers, args.protect_closing_slack, args.focus_lot)
    control, best, due, beam = probe.search(args.width, args.placements, args.rounds)
    summary = dict(version=version, inputSha256=reference['inputSha256'],
                   sourceScheduleSha256=hint_sha, sourceScore=hint_audit['score'],
                   probeSha256=probe_sha, threshold=probe.target,
                   stats=dict(probe.stats), layers=dict(probe.depth),
                   scope=('focus route with singleton BAKE moved and active calendars'
                          if args.focus_lot else 'fixed BAKE and active calendars'),
                   parameters=dict(core=args.core, seconds=args.seconds, rounds=args.rounds,
                                   width=args.width, placements=args.placements, spreadLate=args.spread_late,
                                   preferUpstream=args.prefer_upstream, reduceChangeovers=args.reduce_changeovers,
                                   protectClosingSlack=args.protect_closing_slack, focusLot=args.focus_lot),
                   originalGraphScore=control.score, archiveSignature=hint_audit['businessSignature'],
                   bestGraphScore=best.score, bestLatenessGraphScore=due.score,
                   latestGraphLatenessMinutes=[delay/MIN for _, delay in due.lateness],
                   wireSeconds=monotonic()-probe.started)
    if args.focus_lot:
        focus_end = probe.routes[args.focus_lot][-1]
        summary['focusLotFinishMs'] = {name: state.witness.end[focus_end]
                                       for name, state in (('original', control), ('best', best), ('bestFocused', due))}
        summary['focusLotMovableSingletonBakes'] = len(probe.focus_bake)
    write_json(run/'graph-summary.json', summary)

    candidates = []
    for state in [due, best, *beam]:
        if len(candidates) < 3 and all(state.signature != old.signature for old in candidates):
            candidates.append(state)
    (run/'candidate-order-templates.json').write_text(json.dumps([
        dict(graphScore=state.score, latenessMinutes=[delay/MIN for _, delay in state.lateness],
             template=[dict(lotKey=key[0], opIndex=key[1], **row)
                       for key, row in probe.template(state).items()])
        for state in candidates
    ], indent=2)+'\n', encoding='utf-8')
    memory_deadline = monotonic() + args.memory_wait_seconds
    while psutil.virtual_memory().available / (1024**2) < args.minimum_replay_mib:
        if monotonic() >= memory_deadline:
            print('replay deferred for memory; graph results and templates are durable', flush=True)
            return 2
        sleep(5)

    replay_version = current_version() if args.focus_lot else None
    from exact_scheduler import solve_exact

    verified = None
    with (run/'calendar-replays.jsonl').open('w', encoding='utf-8', buffering=1) as log:
        if args.focus_lot:
            replays = [(state, False, 28) for state in candidates if state.signature != control.signature][:2]
        else:
            replays = [(state, True, 22) for state in candidates]
            if best.score > control.score:
                replays.append((best, False, 24))
        for index, (state, require_all, seconds) in enumerate(replays, 1):
            template = probe.template(state)
            if args.focus_lot:
                if psutil.virtual_memory().available / (1024**2) < args.minimum_replay_mib:
                    log.write(json.dumps(dict(trial=index, status='host-memory-guard'))+'\n')
                    break
                resource_template = probe.resource_template(state, hint)
                template_path = run/f'focused-resource-template-{index}.json.gz'
                write_gzip(template_path, resource_template)
                template_hash = file_sha256(template_path)
                log.write(json.dumps(dict(trial=index, status='started', resourceTemplateSha256=template_hash,
                                          replayVersion=replay_version))+'\n')
                try:
                    result = solve_exact(data, options, wall_seconds=seconds, hint=hint,
                                         mode='fixed-order-calendar', resource_order_template=resource_template,
                                         required_monthly_lots=(args.focus_lot,), strict_improve='completedWafers',
                                         primary_only=True)
                except MemoryError:
                    log.write(json.dumps(dict(trial=index, status='memory-error'))+'\n')
                    break
                result['focusedResourceTemplateSha256'] = template_hash
            else:
                result = solve_exact(data, options, wall_seconds=seconds, hint=hint,
                                     mode='fixed-order-calendar', all_monthly=require_all,
                                     cp_order_template=template)
            schedule = result.pop('schedule')
            log.write(json.dumps(dict(trial=index, graphScore=state.score, allMonthly=require_all,
                                      solver=result))+'\n')
            if schedule is None:
                continue
            audit, trajectories = audit_schedule(schedule)
            if audit['hardViolations']:
                raise ValueError('Candidate failed independent verification')
            if args.focus_lot and (audit['score'][0] <= hint_audit['score'][0] or not any(
                    lot['key'] == args.focus_lot and lot['complete'] < schedule['monthEnd']
                    for lot in schedule['lots'])):
                raise ValueError('Focused replay did not independently confirm the strict delivery improvement')
            if args.focus_lot and (Counter(lot['key'] for lot in schedule['lots'])
                                   != Counter(lot['key'] for lot in hint['lots'])):
                raise ValueError('Focused replay changed the complete Lot membership')
            if verified is None or rank(audit['score']) > rank(verified[0]['score']):
                verified = audit, trajectories, schedule, result, template
            if args.focus_lot or audit['score'][0] == probe.target:
                break
    if verified is None:
        print('no schedule from replay', summary, flush=True)
        return 2
    audit, trajectories, schedule, result, template = verified
    write_gzip(case_out/'schedule.json.gz', schedule)
    write_gzip(case_out/'trajectories.json.gz', trajectories)
    template_path = run/'verified-order-template.json'
    template_path.write_text(json.dumps([dict(lotKey=key[0], opIndex=key[1], **row)
                                        for key, row in template.items()])+'\n', encoding='utf-8')
    wall = monotonic()-launch_at
    budget = args.seconds + 90
    matched = rank(audit['score']) >= rank(reference['score'])
    record = dict(case=case_name, temperature='warm', mode='fixed-order-calendar',
                  budgetKind='extended', budgetSeconds=budget, wallSeconds=wall,
                  withinBudget=wall <= budget, reference=reference, version=version,
                  solver=result, solverReturnedFeasible=True, meetsFullEvaluator=matched,
                  achievedAllMonthly=audit['score'][0] == probe.target,
                  focusLot=args.focus_lot, auditedLotCount=len(schedule['lots']),
                  probeSha256=summary['probeSha256'], scheduleSha256=file_sha256(case_out/'schedule.json.gz'),
                  trajectoriesSha256=file_sha256(case_out/'trajectories.json.gz'),
                  sourceScheduleSha256=hint_sha, passed=matched and wall <= budget,
                  newScheduleVersusHint=audit['businessSignature'] != hint_audit['businessSignature'],
                  audit=audit, wipAtCutoff=_wip_at_cutoff(schedule),
                  gainsVsArchive=rank(audit['score']) > rank(hint_audit['score']))
    if replay_version is not None:
        record['replayVersion'] = replay_version
    write_json(case_out/'metrics.json', record)
    print('verified', audit['score'], 'elapsed', record['wallSeconds'], flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
