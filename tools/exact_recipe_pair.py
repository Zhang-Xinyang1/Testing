"""Test complementary pairs of small recipe migrations against the production graph."""

import argparse
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from time import monotonic

import psutil

from exact_graph_beam import REPO, Probe, _source
from exact_recipe_group import apply_candidate, nominations, trial_selection
from run_exact_experiment import file_sha256, write_gzip, write_json


def _group_key(move):
    return tuple(sorted(move[6]))


def place_pair(probe, control, pair):
    """Install both removals and insertions in the incumbent's chain coordinates."""
    graph = probe.graph
    probe.install(control)
    moving = {op for move in pair for op in move[6]}
    insertions = defaultdict(list)
    for move in pair:
        _, _, _, _, receiver, position, members, card = move
        insertions[receiver, position].extend(members)
        for op in members:
            graph.assigned[op] = receiver
            graph.operations[op] = graph.operations[op]._replace(state=(graph.operations[op].state[0], card))
    for index in {resource for move in pair for resource in move[3:5]}:
        chain = []
        for position, op in enumerate(control.chains[index]):
            chain.extend(insertions.get((index, position), ()))
            if op not in moving:
                chain.append(op)
        chain.extend(insertions.get((index, len(control.chains[index])), ()))
        graph.chains[index] = chain
    result = graph.calculate()
    return None if result is None else probe.capture(result, probe.evaluate(result), ())


def _freed_delay(control, addition, removal):
    receiver, position = addition[4:6]
    chain = control.chains[receiver]
    anchor = (control.witness.begin[chain[position]] if position < len(chain)
              else control.witness.end[chain[-1]])
    return min(abs(control.witness.begin[op] - anchor) for op in removal[6])


def _pairs(control, singles):
    candidates = []
    for left, right in combinations(singles, 2):
        first, _, first_late = left
        second, _, second_late = right
        if set(first[6]) & set(second[6]):
            continue
        freed = [(a, b) for a, b in ((first, second), (second, first)) if a[4] == b[3]]
        if not freed and first[3] != second[3]:
            continue
        delay = min((_freed_delay(control, a, b) for a, b in freed), default=float('inf'))
        priority = (-len(freed), first_late[0] == second_late[0], delay,
                    first[0] + second[0], first_late[1] + second_late[1])
        candidates.append((priority, left, right))
    return sorted(candidates)


def _move_record(probe, control, entry):
    move, score, late = entry
    donor, receiver, _, group, card = move[3:]
    return dict(donor=probe.graph.machines[donor]['id'], receiver=probe.graph.machines[receiver]['id'],
                recipe=control.operations[group[0]].state[0], card=card,
                operations=[dict(lotKey=probe.decision[op][0], opIndex=probe.decision[op][1]) for op in group],
                singleGraphScore=score, singleLateLotKey=late[0], singleLateMinutes=late[1] / 60_000)


def pair_selection(probe, control, hint, pair):
    left, right = (trial_selection(probe, control, hint, move) for move in pair)
    operations = {(row['lotKey'], row['opIndex']) for window in (left, right) for row in window['cp']}
    return dict(cp=[dict(lotKey=key, opIndex=index) for key, index in sorted(operations)], bake=[],
                pmIds=sorted(set(left['pmIds']) | set(right['pmIds'])),
                borrowIds=sorted(set(left['borrowIds']) | set(right['borrowIds'])))


def _monitored_relief(probe, control, hint, selection, state):
    movable = {(row['lotKey'], row['opIndex']) for row in selection['cp']}
    protected = {(row['grace']['lotKey'], row['grace']['opIndex']) for row in hint['borrows'] if row.get('grace')}
    report = []
    for lot, delay in state.lateness:
        waits = []
        preceding_delay = 0
        for op in probe.routes[lot]:
            change = state.witness.begin[op] - control.witness.begin[op]
            if op in probe.decision and state.assigned[op] not in probe.graph.locked_cp:
                waits.append((change - preceding_delay, op))
            preceding_delay = state.witness.end[op] - control.witness.end[op]
        largest_waits = []
        for extra_delay, op in sorted(waits, reverse=True)[:2]:
            if extra_delay <= 0:
                continue
            machine = state.assigned[op]
            chain = state.chains[machine]
            index = chain.index(op)
            movable.update(probe.decision[peer] for peer in chain[max(0, index - 1):index + 1])
            largest_waits.append(dict(opIndex=probe.decision[op][1], extraMinutes=extra_delay / 60_000))
        report.append(dict(lotKey=lot, wafer=probe.lots[lot]['wafer'], lateMinutes=delay / 60_000,
                           largestNewCpWaits=largest_waits))
    return dict(selection, cp=[dict(lotKey=key, opIndex=index) for key, index in sorted(movable - protected)]), report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--hint', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--graph-pair-cap', type=int, default=120)
    args = parser.parse_args()
    if not 1 <= args.graph_pair_cap <= 200:
        parser.error('graph pair cap must be between 1 and 200')
    args.out = args.out.resolve()
    if args.out == REPO or REPO in args.out.parents:
        parser.error('--out must be outside the worktree')
    if psutil.virtual_memory().available <= 3 * 2**30:
        parser.error('host available physical memory must exceed 3 GiB')
    args.case, args.archive = 'allcp', None
    implementation = file_sha256(Path(__file__))
    data, _, reference, hint, audit, hint_sha, _ = _source(args)
    probe = Probe(data, hint, 30)
    witness = probe.graph.calculate()
    if witness is None:
        raise ValueError('The audited plan could not be represented by the production graph')
    control = probe.capture(witness, probe.evaluate(witness), ())
    if len(hint['lots']) != 449 or control.lateness or audit['score'][0] != 10381:
        raise ValueError('Expected the complete audited all-CP delivery plan')
    choices = nominations(probe, control, 20)
    singles = defaultdict(list)
    singles_checked = 0
    for move in choices:
        if monotonic() >= probe.deadline:
            break
        state = apply_candidate(probe, control, move)
        singles_checked += 1
        if (state is None or len(state.lateness) != 1 or state.score[0] != 10356
                or state.score[2] <= control.score[2]):
            continue
        singles[_group_key(move)].append((move, state.score, state.lateness[0]))
    selected = [row for group in singles.values()
                for row in sorted(group, key=lambda row: (row[2][1], row[0][0]))[:4]]
    pairs = _pairs(control, selected)
    best, pair_checked = [], 0
    for _, first, second in pairs[:args.graph_pair_cap]:
        if monotonic() >= probe.deadline:
            break
        state = place_pair(probe, control, (first[0], second[0]))
        pair_checked += 1
        if state is None or state.score[0] < 10331 or state.score[2] <= -audit['score'][2]:
            continue
        best.append((state.score, first, second))
    best.sort(key=lambda row: row[0], reverse=True)
    args.out.mkdir(parents=True)
    saved, seen = [], set()
    for recorded, evaluated, first, second in [
        *((score, True, left, right) for score, left, right in best),
        *((None, False, left, right) for _, left, right in pairs),
    ]:
        pair = (first[0], second[0])
        key = tuple(sorted(map(_group_key, pair)))
        if key in seen:
            continue
        seen.add(key)
        index = len(saved) + 1
        selection = pair_selection(probe, control, hint, pair)
        write_json(args.out / f'selection-{index}.json', selection)
        late, opened = [], 0
        if evaluated:
            state = place_pair(probe, control, pair)
            write_json(args.out / f'cp-order-{index}.json', [dict(lotKey=key[0], opIndex=key[1], **row)
                                                            for key, row in probe.template(state).items()])
            relief, late = _monitored_relief(probe, control, hint, selection, state)
            write_json(args.out / f'relief-selection-{index}.json', relief)
            opened = len(relief['cp'])
            if index == 1:
                write_gzip(args.out / 'first-resource-order.json.gz', probe.resource_template(state, hint))
        saved.append(dict(index=index, pairedGraphScore=recorded,
                          first=_move_record(probe, control, first), second=_move_record(probe, control, second),
                          sharedDonor=pair[0][3] == pair[1][3],
                          recipientFreedByOtherGroup=sum(a[4] == b[3] for a, b in (pair, pair[::-1])),
                          candidateOpeningCp=len(selection['cp']),
                          candidateOpeningAppointments=len(selection['pmIds']) + len(selection['borrowIds']),
                          graphLateLots=late, reliefOpeningCp=opened))
        if len(saved) == 4:
            break
    write_json(args.out / 'pairs.json', dict(
        sourceScore=audit['score'], sourceScheduleSha256=hint_sha, inputSha256=reference['inputSha256'],
        implementationSha256=implementation, graphSinglesNominated=len(choices), graphSinglesChecked=singles_checked,
        retainedSingleGroups=len(singles), retainedSingleMoves=len(selected), structurallyRelatedPairs=len(pairs),
        graphPairsChecked=pair_checked, graphCandidates=len(best), wallSeconds=monotonic()-probe.started,
        selected=saved, scope='production graph nominations, pending complete active-calendar replay',
    ))
    print('single groups', len(singles), 'related pairs', len(pairs), 'checked', pair_checked,
          'saved', len(saved), flush=True)


if __name__ == '__main__':
    main()
