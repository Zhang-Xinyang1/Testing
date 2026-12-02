"""PM and borrowed equipment calendars for the complete CP-SAT model."""

from collections import defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model

from borrow_rules import grace_evidence, observed_cp_task, observed_lots
from platforms import card_type_allows, dedicated_card_types
from scheduler import DAY, HOUR, MIN, local_day, parse_date


@dataclass
class _Maintenance:
    record: dict
    start: object


@dataclass
class _GraceChoice:
    selected: object
    key: tuple


@dataclass
class _ProcessingWindow:
    operation: object
    earliest_start: int
    earliest_end: int
    latest_end: int
    two_wafer_ticks: int


@dataclass
class _Borrow:
    record: dict
    start: object
    nominal: object
    nominal_end: object
    choices: list
    restore: object = None
    observed: dict = None


@dataclass
class FlexibleCalendars:
    model: object
    ctx: dict
    grid: object
    cp_intervals: dict
    bake_intervals: dict
    maintenance: list
    borrows: list

    def bind_cp(self, cp):
        """Bind each grace witness to the same machine as the reservation."""
        indices = cp.machine_indices
        for borrow in self.borrows:
            machine = indices[borrow.record['eqp']]
            for choice in borrow.choices:
                assignment = cp.machine_assignment(*choice.key)
                if isinstance(assignment, int):
                    if assignment != machine:
                        self.model.add(choice.selected == 0)
                else:
                    self.model.add(assignment == machine).only_enforce_if(choice.selected)

    def render(self, solver):
        """Install the solved windows and rebuild independent grace evidence."""
        machines = self.ctx['machineMap']
        resources = machines | {chamber['id']: chamber for chamber in self.ctx['chambers']}
        tasks = {(task['lotKey'], task['opIndex']): task for machine in machines.values()
                 for task in machine['tasks']}
        for maintenance in self.maintenance:
            record = maintenance.record
            start = self.grid.absolute(solver.value(maintenance.start))
            duration = record['hours'] * HOUR
            record.update(start=start, end=start + duration)
            for key in record['resources']:
                resource = resources[key]
                resource['pm'].append([start, record['end']])
                resource['pmMs'] += duration

        for borrow in self.borrows:
            if borrow.restore is not None and not solver.value(borrow.restore):
                continue
            record = borrow.record
            start = self.grid.absolute(solver.value(borrow.start))
            record.update(start=start, end=start + record['duration'], status='on-time',
                          delay=0, reserved=True)
            record.pop('suggestion', None)
            record.pop('reason', None)
            machine = machines[record['eqp']]
            witness = borrow.observed
            if borrow.restore is not None:
                machine['borrows'].append(record)
            else:
                selected = next((choice.key for choice in borrow.choices
                                 if solver.value(choice.selected)), None)
                if selected is not None:
                    witness = tasks[selected]
            if witness is not None:
                evidence = grace_evidence(record, witness, borrow.nominal, borrow.nominal_end,
                                          witness['start'], witness['end'])
                if evidence is None:
                    raise ValueError('借机两片例外缺少求解排程证据：' + record['id'])
                record.update(status='delayed', delay=start - borrow.nominal, grace=evidence)
            machine['reserved'].append([start, record['end']])
            machine['borrowMs'] += record['duration']

        for resource in resources.values():
            resource['_blocks'] = sorted(resource['reserved'] + resource['pm'])


def _pm_windows(record, grid):
    day = local_day(parse_date(record['early']))
    stop = local_day(parse_date(record['over'])) + DAY - record['hours'] * HOUR
    windows = []
    while day + 8 * HOUR <= stop:
        windows.append((grid.at(day + 8 * HOUR), grid.at(min(day + 15 * HOUR, stop))))
        day += DAY
    return windows


def _add_maintenance(calendar, pm_hint):
    resources = calendar.ctx['machineMap'] | {chamber['id']: chamber
                                               for chamber in calendar.ctx['chambers']}
    for record in calendar.ctx['pmRecords']:
        if record['fixed']:
            continue
        duration = record['hours'] * HOUR
        windows = _pm_windows(record, calendar.grid)
        start = calendar.model.new_int_var_from_domain(cp_model.Domain.from_intervals(windows),
                                                       record['id'] + '_start')
        interval = calendar.model.new_fixed_size_interval_var(
            start, calendar.grid.duration(duration), record['id'],
        )
        for key in record['resources']:
            resource = resources[key]
            resource['pm'].remove([record['start'], record['end']])
            resource['pmMs'] -= duration
            output = calendar.cp_intervals if resource['kind'] == 'cp' else calendar.bake_intervals
            output[key].append(interval)
        if record['id'] in pm_hint:
            calendar.model.add_hint(start, calendar.grid.at(pm_hint[record['id']]['start']))
        calendar.maintenance.append(_Maintenance(record, start))


def _operations_by_machine(ctx, routes, grid):
    data = ctx['data']
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    restrictions = dedicated_card_types(data)
    groups = defaultdict(list)
    for machine in ctx['machines']:
        if machine['available']:
            groups[machine['type']].append(machine['id'])
    result = defaultdict(list)
    compatible = {}
    for route in routes.values():
        for op in route:
            if not op.step.startswith('CP') or op.minutes <= 0:
                continue
            key = (tuple(op.allowed_types), op.recipe)
            if key not in compatible:
                compatible[key] = [machine for group in op.allowed_types for machine in groups[group]
                                   if (machine, op.recipe) not in forbidden and any(
                                       card_type_allows(restrictions, card, group)
                                       for card in cards.get(op.recipe, ()))]
            if compatible[key]:
                end = op.end.proto.domain
                window = _ProcessingWindow(op, op.start.proto.domain[0], end[0], end[-1],
                                           grid.duration(2 * op.minutes * MIN))
                for machine in compatible[key]:
                    result[machine].append(window)
    return result


def _grace_candidates(operations, nominal, latest):
    candidates = []
    for window in operations:
        last = min(window.latest_end, latest, nominal + window.two_wafer_ticks)
        first = max(window.earliest_end, nominal + 1)
        if first <= last and window.earliest_start < nominal:
            candidates.append((window.operation, first, last))
    return candidates


def _add_restored_borrow(calendar, record, fixed_wip, hint):
    request = record['req']
    if (request.get('executed') or not request.get('start')
            or not calendar.ctx['machineMap'][record['eqp']]['available']):
        return
    nominal = parse_date(request['start'])
    duration = record['duration']
    nominal_end = nominal + duration
    for task in fixed_wip[record['eqp']]:
        evidence = grace_evidence(record, task, nominal, nominal_end, task['start'], task['end'])
        if evidence is None:
            continue
        restore = calendar.model.new_bool_var(record['id'] + '_restore')
        actual = calendar.grid.at(evidence['actualStart'])
        interval = calendar.model.new_optional_fixed_size_interval_var(
            actual, calendar.grid.duration(duration), restore, record['id'],
        )
        calendar.cp_intervals[record['eqp']].append(interval)
        calendar.borrows.append(_Borrow(record, actual, nominal, nominal_end, [], restore, task))
        if hint:
            calendar.model.add_hint(restore, int(hint.get('status') != 'cancel'))
        return


def _add_borrow(calendar, record, operations, hint, horizon):
    model, grid = calendar.model, calendar.grid
    request = record['req']
    if request.get('executed'):
        return
    nominal_start, nominal_end = record['start'], record['end']
    nominal = grid.at(nominal_start)
    duration = grid.duration(record['duration'])
    if request.get('start'):
        ordinary = (nominal, nominal)
    else:
        day = local_day(parse_date(request['date']))
        ordinary = (grid.at(day + 8 * HOUR), grid.at(day + 15 * HOUR))
    candidates = _grace_candidates(operations, nominal, horizon - duration)
    if not candidates and ordinary[0] == ordinary[1]:
        return
    windows = [ordinary, *((first, last) for _, first, last in candidates)]
    start = model.new_int_var_from_domain(cp_model.Domain.from_intervals(windows),
                                         record['id'] + '_start')
    choices = []
    if candidates:
        normal = model.new_bool_var(record['id'] + '_ordinary')
        model.add_linear_expression_in_domain(
            start, cp_model.Domain.from_intervals([ordinary]),
        ).only_enforce_if(normal)
        witness = (hint or {}).get('grace')
        for index, (operation, first, last) in enumerate(candidates):
            selected = model.new_bool_var(f'{record["id"]}_grace_{index}')
            model.add(operation.start < nominal).only_enforce_if(selected)
            model.add(start == operation.end).only_enforce_if(selected)
            model.add_linear_expression_in_domain(
                start, cp_model.Domain.from_intervals([(first, last)]),
            ).only_enforce_if(selected)
            if operation.present is not None:
                model.add_implication(selected, operation.present)
            key = operation.lot_key, operation.op_index
            choices.append(_GraceChoice(selected, key))
            if hint and hint.get('status') != 'cancel':
                model.add_hint(selected, int(bool(witness) and key == (witness['lotKey'], witness['opIndex'])))
        model.add_exactly_one([normal, *(choice.selected for choice in choices)])
        if hint and hint.get('status') != 'cancel':
            model.add_hint(normal, int(witness is None))
    interval = model.new_fixed_size_interval_var(start, duration, record['id'])
    calendar.cp_intervals[record['eqp']].append(interval)
    calendar.borrows.append(_Borrow(record, start, nominal_start, nominal_end, choices))
    machine = calendar.ctx['machineMap'][record['eqp']]
    machine['reserved'].remove([nominal_start, nominal_end])
    machine['borrowMs'] -= record['duration']
    if hint and hint.get('status') != 'cancel':
        model.add_hint(start, grid.at(hint['start']))


def add_flexible_calendars(ctx, model, routes, grid, horizon, hint=None):
    """Replace movable nominal blocks with shared production-window intervals."""
    calendar = FlexibleCalendars(model, ctx, grid, defaultdict(list), defaultdict(list), [], [])
    pm_hint = {record['id']: record for record in (hint or {}).get('pmRecords', ())}
    borrow_hint = {record['id']: record for record in (hint or {}).get('borrows', ())}
    _add_maintenance(calendar, pm_hint)
    grace = ctx['options'].get('borrowTwoWaferGrace', False)
    operations = _operations_by_machine(ctx, routes, grid) if grace else defaultdict(list)
    fixed_wip = defaultdict(list)
    if grace:
        data = ctx['data']
        source_lots = observed_lots(data)
        for wip in ctx['wip']:
            task = observed_cp_task(wip, source_lots.get(wip.get('lotKey')), data.get('flows', {}))
            if task:
                fixed_wip[task['machine']].append(task)
    for record in ctx['borrows']:
        hinted = borrow_hint.get(record['id'])
        if record['status'] == 'cancel':
            if grace and record['eqp'] in ctx['machineMap']:
                _add_restored_borrow(calendar, record, fixed_wip, hinted)
        else:
            _add_borrow(calendar, record, operations[record['eqp']], hinted, horizon)
    for resource in [*ctx['machines'], *ctx['chambers']]:
        resource['_blocks'] = sorted(resource['reserved'] + resource['pm'])
    return calendar
