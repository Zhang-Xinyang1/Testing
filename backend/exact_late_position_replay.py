"""Recover selected late routes using positions released by other late routes."""

from collections import defaultdict
from copy import deepcopy
from math import isfinite

from cp_reassignment import ScheduleGraph, _wip_protection
from exact_graph_retiming import _borrow_cp_times, _link_schedule, _retiming_controls
from exact_scheduler import _production_calendar
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import gap, groups, input_fingerprint, make_json_safe, render_decoded_schedule


def _move_deferred_batches(plan, lots, deferred):
    outgoing = defaultdict(list)
    for key, index in deferred.items():
        for task in lots[key]['routeTasks']:
            if task['step'] == 'BAKE' and task['opIndex'] >= index:
                outgoing[task['batchId']].append((key, task))
    new_bakes = set()
    old_clocks = {}
    sources = list(plan['batches'])
    used = {batch['id'] for batch in sources}
    counter = max((int(key[2:]) for key in used if key.startswith('B-') and key[2:].isdigit()), default=0)
    by_chamber = {chamber['id']: [] for chamber in plan['chambers']}
    retained = []
    for original in sources:
        move = outgoing.get(original['id'], ())
        removed = {key for key, _ in move}
        if len(removed) != len(move):
            raise ValueError('A deferred Lot appears twice in one source batch')
        members = [lot for lot in original['lots'] if lot['key'] not in removed]
        if len(members) + len(removed) != len(original['lots']):
            raise ValueError('A deferred bake operation does not belong to its source batch')
        if members:
            original.update(lots=members, wafers=sum(lot['wafer'] for lot in members))
            retained.append(original)
            by_chamber[original['chamber']].append(original)
            old_clocks[original['id']] = tuple(original[key] for key in ('start', 'processStart', 'release', 'end'))
        if not move:
            continue
        counter += 1
        key = f'B-{counter:06d}'
        tail = [lots[key] for key, _ in move]
        batch = dict(original, id=key, lots=tail, wafers=sum(lot['wafer'] for lot in tail),
                     platform=tail[0]['platform'], week=tail[0]['week'])
        retained.append(batch)
        by_chamber[original['chamber']].append(batch)
        new_bakes.add(key)
        for _, task in move:
            task.update(batchId=key, chamber=batch['chamber'])
    plan['batches'] = retained
    for chamber in plan['chambers']:
        chamber['batches'] = sorted(by_chamber[chamber['id']],
                                    key=lambda batch: (batch['id'] in new_bakes, batch['start'], batch['id']))
    for key in deferred:
        lot = lots[key]
        bake_tasks = [task for task in lot['routeTasks'] if task['step'] == 'BAKE']
        lot['bakeTasks'] = [task['batchId'] for task in bake_tasks]
        if bake_tasks:
            lot.update(batchId=bake_tasks[-1]['batchId'], bakeChamber=bake_tasks[-1]['chamber'])
    return old_clocks, new_bakes


def _move_cp(plan, cp, lots, inserted, deferred, locked_machines):
    by_machine = {machine['id']: [] for machine in plan['machines']}
    machine_rows = {machine['id']: machine for machine in plan['machines']}
    deferred_cp = {key for key in cp if key[0] in deferred and key[1] >= deferred[key[0]]}
    if deferred_cp & inserted.keys() or inserted.keys() - cp.keys():
        raise ValueError('A proposed insertion must reference a distinct source CP operation')
    if any(cp[key]['machine'] in locked_machines for key in deferred_cp | inserted.keys()):
        raise ValueError('A replacement changes a fixed-WIP CP sequence')
    for key, choice in inserted.items():
        task = cp[key]
        machine = machine_rows.get(choice['machine'])
        if machine is None or machine['id'] in locked_machines:
            raise ValueError('An insertion machine must exist and allow CP sequence changes')
        if machine['type'] not in groups(lots[key[0]]['platform']):
            raise ValueError('An insertion machine is outside the Lot platform')
        if type(choice['end']) not in (int, float) or not isfinite(choice['end']):
            raise ValueError('An insertion must have a finite pure-processing end')
        task.update(machine=machine['id'], eqp=machine['id'], type=machine['type'], card=choice['card'],
                    start=choice['end']-task['duration'], end=choice['end'])
    for key, task in cp.items():
        by_machine[task['machine']].append((key in deferred_cp, task['start'], key, task))
    for machine in plan['machines']:
        machine['tasks'] = [task for _, _, _, task in sorted(by_machine[machine['id']])]
    return deferred_cp


def replay_late_positions(data, source, inserted, deferred, *, options=None):
    """Keep protected CP processing clocks, original batch clocks and appointments.

    The inserted positions name the machine, card and pure-processing end of
    a CP operation. The late donors' suffixes use existing resource sequences
    after the month boundary. The caller independently audits any result.
    """
    normalized = normalize_platforms(data)
    normalized['wip'] = resolve_wip(normalized)
    fingerprint = input_fingerprint(normalized)
    if source['changeovers']['inputSha256'] != fingerprint:
        raise ValueError('The source schedule does not belong to the frozen input')
    controls = _retiming_controls(normalized, source, options)
    plan = deepcopy(source)
    plan['data'] = normalized
    locked, anchors, wip = _wip_protection(plan)
    if wip['unsupported']:
        raise ValueError('The source has unsupported fixed WIP')
    cp, lots = _link_schedule(plan)
    entering = {lot for lot, _ in inserted}
    affected = entering | deferred.keys()
    if (not inserted or not deferred or entering & deferred.keys()
            or affected - lots.keys() or any(lots[key]['complete'] < plan['monthEnd'] for key in affected)):
        raise ValueError('Only independent already-late Lots may supply or receive these positions')
    if any(type(index) is not int or not 0 <= index < len(lots[key]['routeTasks']) for key, index in deferred.items()):
        raise ValueError('Every deferred suffix must start at an original route operation')
    required_monthly = entering | {lot['key'] for lot in lots.values()
                                   if plan['start'] <= lot['complete'] < plan['monthEnd']}
    borrow_pins = _borrow_cp_times(plan, cp)
    if any(key in inserted or (key[0] in deferred and key[1] >= deferred[key[0]]) for key in borrow_pins):
        raise ValueError('A borrowing witness cannot be moved')
    locked_machines = {plan['machines'][index]['id'] for index in locked}
    deferred_cp = _move_cp(plan, cp, lots, inserted, deferred, locked_machines)
    clocks, late_bakes = _move_deferred_batches(plan, lots, deferred)
    fixed_cp = {key: (task['start'], task['end']) for key, task in cp.items() if key not in deferred_cp}
    graph = ScheduleGraph(plan, gap, locked, anchors, fixed_cp_times=fixed_cp)
    recipe_cards = {row['recipe']: set(row['cards']) for row in normalized['recipes']}
    for i, op in enumerate(graph.operations):
        if op.kind == 'cp':
            task = op.task
            key = task['lotKey'], task['opIndex']
            machine = graph.machines[graph.assigned[i]]
            if key in inserted and ((machine['id'], task['recipe']) in graph.banned or not machine['available']
                                   or task['card'] not in recipe_cards[task['recipe']]
                                   or not graph.card_allowed(task['card'], graph.assigned[i])):
                raise ValueError('A proposed CP position is not business-eligible')
            if key in deferred_cp:
                graph.release[i] = max(graph.release[i], plan['monthEnd'])
        elif op.kind == 'bake':
            key = op.task['id']
            release = plan['monthEnd'] if key in late_bakes else clocks[key][0]
            graph.release[i] = max(graph.release[i], release)
    witness = graph.calculate()
    if witness is None:
        raise ValueError('The proposed positions conflict with precedence, preparation or the real calendar')
    for lot, route in graph.lot_routes:
        complete = witness.end[route[-1]]
        if lot['key'] in required_monthly and not plan['start'] <= complete < plan['monthEnd']:
            raise ValueError('A protected or entering Lot misses the strict month boundary')
        if lot['key'] in deferred and complete < plan['monthEnd']:
            raise ValueError('A donor did not stay after the month boundary')
    graph.apply(witness)
    if any(tuple(batch[key] for key in ('start', 'processStart', 'release', 'end')) != clocks[batch['id']]
           for batch in plan['batches'] if batch['id'] in clocks):
        raise ValueError('The proposal moved an existing furnace batch')
    ctx = _production_calendar(normalized, controls)
    ctx.update({key: plan[key] for key in ('lots', 'machines', 'chambers', 'cards', 'pmRecords', 'borrows', 'batches', 'wip')})
    result = render_decoded_schedule(ctx, witness.span, True)
    result['runMs'] = 0
    result['changeovers']['inputSha256'] = fingerprint
    result['optimization'] = dict(algorithm='verified-late-position-pure-graph', objective='overall-mps')
    return make_json_safe(result)
