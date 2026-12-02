"""Nominate and graph-check small CP recipe group moves against a verified plan."""

import argparse
from collections import defaultdict
from itertools import permutations
from pathlib import Path
from time import monotonic

import psutil

from exact_graph_beam import REPO, Probe, _source
from changeovers import CHANGE_TYPES
from scheduler import HOUR, gap
from run_exact_experiment import SCENARIOS, file_sha256, write_json


def _change(graph, machine, left, right):
    if right is None:
        return 0
    if left is None:
        anchor = graph.cp_anchors.get(machine)
        if anchor is None:
            return 0
        left = anchor[1]
    return int(graph.setup(left, right)[0] in CHANGE_TYPES)


def _sequence_changes(graph, machine, chain):
    states = [None, *(graph.operations[op].state for op in chain)]
    return sum(_change(graph, machine, left, right) for left, right in zip(states, states[1:]))


def _receiver_nominations(probe, control, source, group, recipe, receiving):
    graph = probe.graph
    chain = control.chains[receiving]
    machine = graph.machines[receiving]
    occurrences = [i for i, op in enumerate(chain) if control.operations[op].state[0] == recipe]
    if not occurrences or (machine['id'], recipe) in graph.banned:
        return
    routes = [probe.decision[op] for op in group]
    if any(machine['type'] not in probe.allowed[lot] for lot, _ in routes):
        return
    witness = control.witness
    for position in sorted({i + off for i in occurrences for off in (0, 1)}):
        left = chain[position - 1] if position else None
        right = chain[position] if position < len(chain) else None
        prior = control.operations[left].state if left is not None else None
        following = control.operations[right].state if right is not None else None
        nearby = {state[1] for state in (prior, following) if state is not None and state[0] == recipe}
        for card in sorted(nearby):
            if not graph.card_allowed(card, receiving):
                continue
            mount = (recipe, card)
            added = (_change(graph, receiving, prior, mount) + _change(graph, receiving, mount, following)
                     - _change(graph, receiving, prior, following))
            first = witness.end[left] if left is not None else graph.start
            before = prior if prior is not None else (machine['initialRecipe'], machine['initialCard'])
            if left is None and receiving in graph.cp_anchors:
                first, before = graph.cp_anchors[receiving]
            empty = left is None and receiving not in graph.cp_anchors and graph.initial_empty[machine['id']]
            prep = graph.setup(before, mount, empty)
            for ordered in permutations(group):
                end = first
                total_delay = 0
                for index, op in enumerate(ordered):
                    key, step = probe.decision[op]
                    route = probe.routes[key]
                    ready = witness.end[route[step - 1]] if step else graph.release[op]
                    length = control.operations[op].processing + (prep[1] + prep[2] if index == 0 else 0)
                    end = gap(machine['_blocks'], max(ready, end), length, True) + length
                    total_delay += max(0, end - witness.end[op])
                spill = max(0, end - witness.begin[right]) if right is not None else 0
                yield added, spill, total_delay, source, receiving, position, ordered, card


def nominations(probe, control, choices_per_group):
    """Use actual CP predecessor-state changes to rank whole group moves."""
    graph = probe.graph
    eligible = [i for i, machine in enumerate(graph.machines) if machine['available'] and i not in graph.locked_cp]
    candidates = []
    for source in eligible:
        chain = control.chains[source]
        groups = defaultdict(list)
        for op in chain:
            groups[control.operations[op].state[0]].append(op)
        initial = _sequence_changes(graph, source, chain)
        for recipe, grouped in groups.items():
            if len(grouped) > 2:
                continue
            remaining = [op for op in chain if op not in grouped]
            saved = initial - _sequence_changes(graph, source, remaining)
            if saved <= 0:
                continue
            possibilities = [(-saved + added, spill, delay, donor, receiver, pos, ordered, card)
                             for receiver_index in eligible if source != receiver_index
                             for added, spill, delay, donor, receiver, pos, ordered, card in
                             _receiver_nominations(probe, control, source, grouped, recipe, receiver_index)
                             if added < saved]
            candidates.extend(sorted(possibilities)[:choices_per_group])
    return sorted(candidates)


def _operation_row(probe, op):
    lot, step = probe.decision[op]
    return {'lotKey': lot, 'opIndex': step}


def trial_selection(probe, control, hint, candidate):
    """Open the migrating CP group, adjacent receiver work and nearby appointments."""
    _, _, _, source, receiver, pos, members, _ = candidate
    resource = probe.graph.machines[receiver]['id']
    chain = control.chains[receiver]
    donor_chain = control.chains[source]
    protected = {(r['grace']['lotKey'], r['grace']['opIndex']) for r in hint['borrows'] if r.get('grace')}
    unlocked = set(members) | set(chain[max(0, pos - 1):pos + 1])
    for op in members:
        origin = donor_chain.index(op)
        unlocked.update(donor_chain[max(0, origin - 1):origin + 2])
    anchor = control.witness.begin[chain[pos]] if pos < len(chain) else control.witness.end[chain[-1]]
    donor = probe.graph.machines[source]['id']
    relevant = {donor, resource}
    pm = [row['id'] for row in hint['pmRecords'] if row.get('start') is not None
          and row.get('eqp') in relevant and abs(row['start'] - anchor) <= 72 * HOUR]
    borrow = [row['id'] for row in hint['borrows'] if row.get('start') is not None
              and row.get('eqp') in relevant and abs(row['start'] - anchor) <= 72 * HOUR]
    return dict(cp=[_operation_row(probe, op) for op in sorted(unlocked) if probe.decision[op] not in protected],
                bake=[], pmIds=pm, borrowIds=borrow)


def apply_candidate(probe, control, candidate):
    graph = probe.graph
    _, _, _, source, receiver, pos, members, card = candidate
    probe.install(control)
    graph.chains[source] = [op for op in graph.chains[source] if op not in members]
    graph.chains[receiver][pos:pos] = list(members)
    for op in members:
        graph.assigned[op] = receiver
        graph.operations[op] = graph.operations[op]._replace(state=(graph.operations[op].state[0], card))
    witness = graph.calculate()
    return None if witness is None else probe.capture(witness, probe.evaluate(witness), ())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--hint', type=Path)
    source.add_argument('--archive', type=Path)
    parser.add_argument('--case', choices=SCENARIOS, default='allcp')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--seconds', type=int, default=35)
    parser.add_argument('--choices-per-group', type=int, default=8)
    parser.add_argument('--save', type=int, default=5)
    parser.add_argument('--near-miss-wafers', type=int, default=0,
                        help='retain graph templates with at most this delivery shortfall for exact replay')
    args = parser.parse_args()
    if min(args.seconds, args.choices_per_group, args.save) <= 0:
        parser.error('seconds, choices per group and save count must be positive')
    if args.near_miss_wafers < 0:
        parser.error('near-miss wafer limit must be nonnegative')
    if psutil.virtual_memory().available < 3 * 2**30:
        parser.error('less than 3 GiB of available physical memory')
    args.out = args.out.resolve()
    if args.out == REPO or REPO in args.out.parents:
        parser.error('--out must be outside this worktree')
    implementation = file_sha256(Path(__file__))
    data, _, reference, hint, audit, hint_sha, _ = _source(args)
    probe = Probe(data, hint, args.seconds)
    initial = probe.graph.calculate()
    if initial is None:
        raise ValueError('The audited plan could not be represented by the scheduling graph')
    control = probe.capture(initial, probe.evaluate(initial), ())
    choices = nominations(probe, control, args.choices_per_group)
    args.out.mkdir(parents=True)
    best, evaluated, feasible = [], 0, 0
    for candidate in choices:
        if monotonic() >= probe.deadline:
            break
        state = apply_candidate(probe, control, candidate)
        evaluated += 1
        if state is None:
            continue
        feasible += 1
        shortfall = audit['score'][0] - state.score[0]
        if not 0 <= shortfall <= args.near_miss_wafers or state.score[1] < -audit['score'][1]:
            continue
        best.append((state.score, candidate))
        best.sort(reverse=True)
        del best[args.save * 4:]

    output = []
    chosen_groups = set()
    # Retain graph improvements first and enough distinct nominations for active exact replay.
    for score, candidate in [*best, *((None, choice) for choice in choices)]:
        change, _, _, donor, receiver, _, group, card = candidate
        group_key = tuple(sorted(group))
        if group_key in chosen_groups:
            continue
        chosen_groups.add(group_key)
        index = len(output) + 1
        selection = trial_selection(probe, control, hint, candidate)
        write_json(args.out / f'selection-{index}.json', selection)
        row = dict(index=index, estimatedWholeChangeDelta=change, graphScore=score,
                   projectedDeliveryShortfallWafers=None if score is None else audit['score'][0] - score[0],
                   donor=probe.graph.machines[donor]['id'], receiver=probe.graph.machines[receiver]['id'],
                   card=card, recipe=control.operations[group[0]].state[0],
                   moved=[_operation_row(probe, op) for op in group], selectionCp=len(selection['cp']),
                   movableAppointments=len(selection['pmIds']) + len(selection['borrowIds']))
        if score is not None:
            state = apply_candidate(probe, control, candidate)
            template = probe.template(state)
            write_json(args.out / f'cp-order-{index}.json', [dict(lotKey=key[0], opIndex=key[1], **task)
                                                          for key, task in template.items()])
        output.append(row)
        if len(output) >= args.save:
            break
    write_json(args.out / 'nominations.json', dict(
        scope='graph nominations and independently audited source; target feasibility is unverified',
        sourceScore=audit['score'], sourceScheduleSha256=hint_sha, inputSha256=reference['inputSha256'],
        graphSourceScore=control.score, sourceImplementationSha256=implementation,
        permittedGraphShortfallWafers=args.near_miss_wafers,
        nominated=len(choices), evaluated=evaluated, acyclic=feasible, wallSeconds=monotonic() - probe.started,
        selected=output,
    ))
    print('source', audit['score'], 'nominated', len(choices), 'checked', evaluated, 'selected', len(output), flush=True)


if __name__ == '__main__':
    main()
