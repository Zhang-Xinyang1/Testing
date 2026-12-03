"""Render resource orders with the current production calendar and route graph."""

from collections import defaultdict
from copy import deepcopy
from math import isfinite

from borrow_rules import grace_evidence, nominal_window
from cp_reassignment import ScheduleGraph, _wip_protection
from exact_scheduler import _production_calendar
from input_rules import resolve_wip
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import DAY, gap, groups, input_fingerprint, is_plan_time, local_day, make_json_safe, parse_date, render_decoded_schedule


def _operation_key(task):
    return task['lotKey'], task['opIndex']


def _move_date_borrows(plan, starts):
    if not starts:
        return
    records = {row['id']: row for row in plan['borrows']}
    if starts.keys() - records.keys():
        raise ValueError('Unknown borrowing appointment in graph retiming')
    by_machine = defaultdict(list)
    for key, start in starts.items():
        row = records[key]
        request = row['req']
        if (type(start) not in (int, float) or not isfinite(start) or row['status'] != 'on-time'
                or row.get('grace') or not request.get('date') or request.get('start') or request.get('executed')):
            raise ValueError('Only accepted ordinary date-only appointments may move')
        first, last = nominal_window(request)
        if not first <= start <= last:
            raise ValueError('The new borrowing start is outside its allowed window')
        by_machine[row['eqp']].append((row, start, start + row['duration']))

    for machine in plan['machines']:
        updates = by_machine.get(machine['id'], ())
        if not updates:
            continue
        for field in ('_blocks', 'reserved'):
            remaining = [list(span) for span in machine[field]]
            for row, _, _ in updates:
                remaining.remove([row['start'], row['end']])
            for _, start, end in updates:
                if any(start < right and left < end for left, right in remaining):
                    raise ValueError('A moved borrowing appointment intersects another reservation')
                remaining.append([start, end])
            machine[field] = sorted(remaining)
        for row, start, end in updates:
            row.update(start=start, end=end)
        for row in machine['borrows']:
            if row['id'] in starts:
                current = records[row['id']]
                row.update(start=current['start'], end=current['end'])


def move_ordinary_appointments(plan, borrow_starts, maintenance_starts):
    """Apply a joint clock placement to a private copy of a verified calendar."""
    resources = {row['id']: row for row in plan['machines']+plan['chambers']}
    pm = {row['id']: row for row in plan['pmRecords']}
    if maintenance_starts.keys() - pm.keys():
        raise ValueError('Unknown maintenance appointment in graph retiming')
    edits = []
    for key, start in maintenance_starts.items():
        row = pm[key]
        duration = row['end']-row['start']
        earliest = local_day(parse_date(row['early']))
        latest = local_day(parse_date(row['over']))+DAY-duration
        if (type(start) not in (float, int) or not isfinite(start) or row['fixed']
                or not earliest <= start <= latest or not is_plan_time(start)):
            raise ValueError('Maintenance must move within an allowed workday window')
        for resource in row['resources']:
            for field in ('pm', '_blocks'):
                resources[resource][field].remove([row['start'], row['end']])
        edits.append((row, start, start+duration))
    _move_date_borrows(plan, borrow_starts)
    for row, start, end in edits:
        for name in row['resources']:
            resource = resources[name]
            if any(start < right and left < end for left, right in resource['_blocks']):
                raise ValueError('Moved maintenance intersects another reservation')
            for field in ('pm', '_blocks'):
                resource[field].append([start, end])
                resource[field].sort()
        row.update(start=start, end=end)


def _link_schedule(plan):
    # Saved JSON contains independent copies of the same production rows.
    cp = {_operation_key(task): task for task in plan['cpTasks']}
    lots = {lot['key']: lot for lot in plan['lots']}
    for lot in lots.values():
        lot['routeTasks'] = [cp[lot['key'], task['opIndex']] if task['step'].startswith('CP') else task
                             for task in lot['routeTasks']]
        lot['cpTasks'] = [task for task in lot['routeTasks'] if task['step'].startswith('CP')]
    batches = {batch['id']: batch for batch in plan['batches']}
    for batch in batches.values():
        batch['lots'] = [lots[lot['key']] for lot in batch['lots']]
    for machine in plan['machines']:
        machine['tasks'] = [cp[_operation_key(task)] for task in machine['tasks']]
    for chamber in plan['chambers']:
        chamber['batches'] = [batches[batch['id']] for batch in chamber['batches']]
    return cp, lots


def _borrow_cp_times(plan, cp):
    fixed = {}
    for record in plan['borrows']:
        grace = record.get('grace')
        if not grace or grace['evidenceSource'] == 'fixed-wip':
            continue
        key = grace['lotKey'], grace['opIndex']
        task = cp.get(key)
        expected = (grace_evidence(record, task, grace['nominalStart'], grace['nominalEnd'],
                                   task['start'], task['end']) if task is not None else None)
        if (expected is None or expected != grace or record['status'] != 'delayed'
                or (record['start'], record['end']) != (expected['actualStart'], expected['actualEnd'])):
            raise ValueError('The source borrowing appointment has no valid CP time witness')
        fixed[key] = (task['start'], task['end'])
    return fixed


def _retiming_controls(data, source, options):
    controls = dict(options or {})
    if any(record.get('grace') for record in source['borrows']):
        flag = 'borrowTwoWaferGrace'
        source_options = source.get('options') or {}
        enabled = controls.setdefault(flag, source_options.get(flag, data.get(flag, False)))
        if enabled is not True:
            raise ValueError('The fixed graph retains borrowing exceptions disabled in these run controls')
    return controls


def _choose_cp_order(graph, data, cp, lots, choices):
    machines = {row['id']: index for index, row in enumerate(graph.machines)}
    cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    restrictions = dedicated_card_types(data)
    if choices.keys() - cp.keys():
        raise ValueError('CP order template contains an unknown operation')
    queues = [[] for _ in graph.machines]
    for index, operation in enumerate(graph.operations):
        if operation.kind != 'cp':
            continue
        task = operation.task
        choice = choices.get(_operation_key(task), {})
        machine = choice.get('machine', task['machine'])
        card = choice.get('card', task['card'])
        clock = choice.get('start', task['start'])
        if machine not in machines or type(clock) not in (int, float) or not isfinite(clock):
            raise ValueError('CP order template requires a known machine and a finite order time')
        previous, destination = graph.assigned[index], machines[machine]
        recipe = task['recipe']
        if index in graph.fixed_cp_times and destination != previous:
            raise ValueError('A CP borrowing witness must stay on its original machine')
        if previous in graph.locked_cp or destination in graph.locked_cp:
            if (machine, card, clock) != (task['machine'], task['card'], task['start']):
                raise ValueError('The CP template would change a fixed-WIP machine order')
        elif (not graph.machines[destination]['available']
              or graph.machines[destination]['type'] not in groups(lots[task['lotKey']]['platform'])
              or (machine, recipe) in graph.banned or card not in cards.get(recipe, ())
              or not card_type_allows(restrictions, card, graph.machines[destination]['type'])):
            raise ValueError('The CP template contains an ineligible machine or card')
        graph.assigned[index] = destination
        graph.operations[index] = operation._replace(state=(recipe, card))
        task['card'] = card
        queues[destination].append((clock, index))
    for index, queue in enumerate(queues):
        graph.chains[index] = [operation for _, operation in sorted(queue)]


def render_fixed_calendar_order(data, source, choices=None, *, options=None, borrow_starts=None,
                                maintenance_starts=None, run_ms=0):
    """Render a feasible candidate using selected CP order and actual appointments.

    ``choices`` is keyed by ``(lotKey, opIndex)``. Each row may prefer a
    machine, card and pure start used for sequence order. Actual clocks are
    recomputed. BAKE assignments and membership follow the accepted source and
    route dependencies. The result requires the independent business audit.
    """
    prepared = normalize_platforms(data)
    prepared['wip'] = resolve_wip(prepared)
    fingerprint = input_fingerprint(prepared)
    if source['changeovers']['inputSha256'] != fingerprint:
        raise ValueError('Schedule graph source belongs to a different frozen input')
    return _render_order(prepared, source, fingerprint, choices, options, borrow_starts, run_ms,
                         maintenance_starts=maintenance_starts)


def render_release_order(data, template, *, options=None):
    """Rebuild a no-WIP resource skeleton against its validated target releases."""
    from input_rules import row_key
    from scheduler import parse_date

    prepared = normalize_platforms(data)
    prepared['wip'] = resolve_wip(prepared)
    source_releases = {lot['key']: parse_date(lot['release']) for lot in template['lots']}
    excluded = {row['lotKey'] for row in (prepared.get('importDiagnostics') or {}).get('excludedLots', ())}
    target_releases = {row_key(index): parse_date(row[4]) for index, row in enumerate(prepared['lots'])}
    target_releases = {key: time for key, time in target_releases.items() if key not in excluded}
    if (prepared['wip'] or template['wip'] or len(source_releases) != len(template['lots'])
            or source_releases != target_releases):
        raise ValueError('The release template does not match the no-WIP target')
    return _render_order(prepared, template, input_fingerprint(prepared), None, options, None, 0)


def _render_order(prepared, source, fingerprint, choices, options, borrow_starts, run_ms, *, maintenance_starts=None):
    controls = _retiming_controls(prepared, source, options)
    plan = deepcopy(source)
    plan['data'] = prepared
    locked, anchors, proof = _wip_protection(plan)
    if proof['unsupported']:
        raise ValueError('Cannot reconcile fixed WIP in the accepted resource graph')
    if borrow_starts or maintenance_starts:
        blocked = {plan['machines'][index]['id'] for index in locked}
        if any(row['id'] in (borrow_starts or {}) and row['eqp'] in blocked for row in plan['borrows']):
            raise ValueError('The borrowing appointment is on a fixed-WIP machine')
        if any(row['id'] in (maintenance_starts or {}) and blocked.intersection(row['resources']) for row in plan['pmRecords']):
            raise ValueError('The maintenance appointment is on a fixed-WIP machine')
        move_ordinary_appointments(plan, borrow_starts or {}, maintenance_starts or {})
    cp, lots = _link_schedule(plan)
    graph = ScheduleGraph(plan, gap, locked, anchors, fixed_cp_times=_borrow_cp_times(plan, cp))
    _choose_cp_order(graph, prepared, cp, lots, choices or {})
    witness = graph.calculate()
    if witness is None:
        raise ValueError('The selected order cannot be realized against the fixed calendar graph')
    graph.apply(witness)
    ctx = _production_calendar(prepared, controls)
    ctx.update({key: plan[key] for key in ('lots', 'machines', 'chambers', 'cards', 'pmRecords', 'borrows', 'batches', 'wip')})
    result = render_decoded_schedule(ctx, witness.span, True)
    result['changeovers']['inputSha256'] = fingerprint
    result['optimization'] = dict(algorithm='verified-graph-retiming', objective='overall-mps')
    result['runMs'] = round(run_ms)
    return make_json_safe(result)
