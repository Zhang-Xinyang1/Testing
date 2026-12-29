"""PM and borrowed equipment calendars for the complete CP-SAT model."""

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite

from ortools.sat.python import cp_model

from borrow_rules import grace_evidence, nominal_window, observed_cp_task, observed_lots
from platforms import card_type_allows, dedicated_card_types
from scheduler import DAY, HOUR, MIN, input_fingerprint, local_day, parse_date


@dataclass(frozen=True)
class AppointmentScope:
    """Allow only selected appointments to move in a calendar neighborhood.

    Other appointments retain their verified reference times, or their
    production nominal records when there is no reference. Disabling grace
    disallows new exceptions while retaining any pinned reference witness.
    """

    movable_pm: frozenset[str] = frozenset()
    movable_borrows: frozenset[str] = frozenset()
    reference: dict | None = None
    allow_grace: bool = True


@dataclass
class _Maintenance:
    record: dict
    start: object


@dataclass
class _ProcessingWindow:
    operation: object
    earliest_start: int
    earliest_end: int
    latest_end: int
    grace_end_ticks: int


@dataclass
class _Borrow:
    record: dict
    start: object
    nominal: object
    nominal_end: object
    choice_index: object = None
    choice_keys: tuple = ()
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
    ordinary_grace_covered: int = 0

    def borrow_grace_state(self):
        return dict(ordinaryCovered=self.ordinary_grace_covered,
                    witnessChoices=sum(row.choice_index is not None for row in self.borrows),
                    optionalRestorations=sum(row.restore is not None for row in self.borrows))

    def bind_cp(self, cp):
        """Bind each grace witness to the same machine as the reservation."""
        indices = cp.machine_indices
        for borrow in self.borrows:
            if borrow.choice_index is None:
                continue
            machine = indices[borrow.record['eqp']]
            assignments = [machine, *(cp.machine_assignment(*key) for key in borrow.choice_keys)]
            if any(not isinstance(assignment, int) or assignment != machine
                   for assignment in assignments):
                self.model.add_element(borrow.choice_index, assignments, machine)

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
            if 'plannedStart' in record:
                delay = start - record['plannedStart']
                record.update(delay=delay, status='delayed' if delay else 'on-time')
            record.pop('suggestion', None)
            record.pop('reason', None)
            machine = machines[record['eqp']]
            witness = borrow.observed
            if borrow.restore is not None:
                machine['borrows'].append(record)
            elif borrow.choice_index is not None:
                selected = solver.value(borrow.choice_index)
                if selected:
                    witness = tasks[borrow.choice_keys[selected - 1]]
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


def production_appointment_windows(kind, request, as_of):
    if kind == 'borrow':
        planned = parse_date(request.get('plannedStart') or request.get('start'))
        if planned is None:
            planned = local_day(parse_date(request['date'])) + 8 * HOUR
        day = local_day(planned)
        first = max(as_of, planned, day + 8 * HOUR)
        last = min(planned + 4 * HOUR, day + 15 * HOUR)
        return [(first, last)] if first <= last else []
    day = local_day(parse_date(request['early']))
    last_finish = local_day(parse_date(request['over'])) + DAY
    last_begin = last_finish - request['hours'] * HOUR
    planned = parse_date(request.get('plannedStart') or request.get('start'))
    earliest = max(as_of, planned) if planned is not None else as_of
    windows = []
    for begin in range(int(max(day, local_day(earliest))), int(last_begin)+1, DAY):
        first = max(begin + 8 * HOUR, earliest)
        last = min(begin + 15 * HOUR, last_begin)
        if first <= last:
            windows.append((first, last))
    return windows


def prepare_production_appointments(ctx, as_of):
    """Keep human cancellations and historic facts, and retain every pending request."""
    for kind, requests, output, prefix in (('pm', ctx['data'].get('pm') or [], ctx['pmRecords'], 'PM'),
                                            ('borrow', ctx['data'].get('borrow') or [], ctx['borrows'], 'BR')):
        seen = set()
        for index, request in enumerate(requests, 1):
            key = str(request.get('id') or f'{prefix}-{index:02d}')
            executed = request.get('executed', False)
            cancelled = request.get('cancelled', False)
            if (key in seen or type(executed) is not bool or type(cancelled) is not bool
                    or (executed and cancelled)):
                raise ValueError(f'{key} 重复或预约状态无效')
            seen.add(key)
            hours = request['hours']
            if type(hours) not in (int, float) or not isfinite(hours) or hours <= 0:
                raise ValueError(f'{key} 的预约时长须为正数')
            machine = ctx['machineMap'].get(request['eqp'])
            resources = [machine] if machine else [row for row in ctx['chambers']
                                                   if row['eqp'] == request['eqp'] and kind == 'pm']
            if not resources:
                raise ValueError(f'{key} 引用了未知设备：{request["eqp"]}')
            duration = hours * HOUR
            record = dict(id=key, eqp=request['eqp'], hours=hours, req=request,
                          resources=[row['id'] for row in resources])
            if cancelled:
                ctx['cancelledAppointments'].append(dict(id=key, eqp=request['eqp'], kind=kind))
                continue
            if kind == 'pm':
                record.update(early=request['early'], due=request.get('due') or request['early'],
                              over=request['over'], fixed=executed, status='window')
            else:
                record.update(duration=duration, delay=0, status='on-time')
            if executed:
                if not (actual := request.get('actualStart') or request.get('start')):
                    raise ValueError(f'{key} 已执行预约须提供实际开始时间')
                start = parse_date(actual)
                record.update(start=start, end=start+duration, reserved=True)
                for resource in resources:
                    resource['pm' if kind == 'pm' else 'reserved'].append([start, start+duration])
                    resource['pmMs' if kind == 'pm' else 'borrowMs'] += duration
                if kind == 'borrow':
                    machine['borrows'].append(record)
            else:
                windows = production_appointment_windows(kind, request, as_of)
                if not windows:
                    ctx['appointmentIssues'].append(dict(id=key, eqp=request['eqp'], kind=kind,
                                                         reason='快照后无合规开始时间'))
                record['_windows'] = windows
                if kind == 'borrow':
                    planned = parse_date(request.get('plannedStart') or request.get('start'))
                    record['plannedStart'] = (planned if planned is not None else
                                              local_day(parse_date(request['date'])) + 8 * HOUR)
                    machine['borrows'].append(record)
            output.append(record)


def _add_production_appointments(calendar, pm_hint, borrow_hint):
    model, grid, ctx = calendar.model, calendar.grid, calendar.ctx
    for kind, records, hints in (('pm', ctx['pmRecords'], pm_hint), ('borrow', ctx['borrows'], borrow_hint)):
        for record in records:
            if '_windows' not in record:
                continue
            windows = record.pop('_windows')
            if not windows:
                model.add(False)
                continue
            ticks = [(grid.at(first), grid.at(last)) for first, last in windows]
            start = model.new_int_var_from_domain(cp_model.Domain.from_intervals(ticks), record['id'] + '_start')
            size = grid.duration(record['hours'] * HOUR)
            interval = model.new_fixed_size_interval_var(start, size, record['id'])
            for key in record['resources']:
                output = calendar.cp_intervals if key in ctx['machineMap'] else calendar.bake_intervals
                output[key].append(interval)
            hint = hints.get(record['id'])
            if (hint and hint.get('status') != 'cancel'
                    and any(first <= hint['start'] <= last for first, last in windows)):
                model.add_hint(start, grid.at(hint['start']))
            if kind == 'pm':
                calendar.maintenance.append(_Maintenance(record, start))
            else:
                nominal = record['plannedStart']
                calendar.borrows.append(_Borrow(record, start, nominal, nominal + record['duration']))


def _pm_windows(record, grid):
    day = local_day(parse_date(record['early']))
    stop = local_day(parse_date(record['over'])) + DAY - record['hours'] * HOUR
    windows = []
    while day + 8 * HOUR <= stop:
        windows.append((grid.at(day + 8 * HOUR), grid.at(min(day + 15 * HOUR, stop))))
        day += DAY
    return windows


def _pin_pm(record, reference, resources, grid):
    start, end = reference['start'], reference['end']
    start_tick = grid.at(start)
    fixed = record['fixed']
    if (record['eqp'] != reference['eqp'] or fixed != reference['fixed']
            or set(record['resources']) != set(reference['resources'])
            or end != start + record['hours'] * HOUR):
        raise ValueError('固定 PM 参考记录不匹配：' + record['id'])
    if (fixed and start != record['start']) or (not fixed and not any(
            first <= start_tick <= last for first, last in _pm_windows(record, grid))):
        raise ValueError('固定 PM 参考时段不符合原计划：' + record['id'])
    for key in record['resources']:
        resource = resources[key]
        resource['pm'].remove([record['start'], record['end']])
        resource['pm'].append([start, end])
    record.update(start=start, end=end)


def _add_maintenance(calendar, pm_hint, active=None, pinned=None):
    resources = calendar.ctx['machineMap'] | {chamber['id']: chamber
                                               for chamber in calendar.ctx['chambers']}
    for record in calendar.ctx['pmRecords']:
        if active is not None and record['id'] not in active:
            if record['id'] in pinned:
                _pin_pm(record, pinned[record['id']], resources, calendar.grid)
            continue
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


def _operations_by_machine(ctx, routes, grid, fixed_cp_machines):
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
            machines = compatible[key]
            if fixed_cp_machines is not None:
                assigned = fixed_cp_machines.get((op.lot_key, op.op_index))
                machines = [assigned] if assigned in machines else []
            if machines:
                end = op.end.proto.domain
                per_wafer = grid.duration(op.minutes * MIN)
                # A fixed processing duration makes start < nominal identical
                # to end <= nominal + pure_duration - 1 on the integer grid.
                grace_end = min(2 * per_wafer, op.wafers * per_wafer - 1)
                window = _ProcessingWindow(op, op.start.proto.domain[0], end[0], end[-1],
                                           grace_end)
                for machine in machines:
                    result[machine].append(window)
    return result


def _grace_candidates(operations, nominal, latest, ordinary_end=None):
    candidates = []
    for window in operations:
        last = min(window.latest_end, latest, nominal + window.grace_end_ticks)
        first = max(window.earliest_end, nominal + 1)
        if ordinary_end is not None:
            first = max(first, ordinary_end + 1)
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
        calendar.borrows.append(_Borrow(record, actual, nominal, nominal_end,
                                        restore=restore, observed=task))
        if hint:
            calendar.model.add_hint(restore, int(hint.get('status') != 'cancel'))
        return


def _add_grace_choice(model, grid, start, ordinary, nominal, candidates, hint, name, ordinary_end):
    choice = model.new_int_var(0, len(candidates), name + '_witness')
    normal = model.new_bool_var(name + '_ordinary')
    model.add(choice == 0).only_enforce_if(normal)
    model.add(choice > 0).only_enforce_if(~normal)
    model.add_linear_expression_in_domain(
        start, cp_model.Domain.from_intervals([ordinary]),
    ).only_enforce_if(normal)
    # Candidate 0 keeps the normal reservation and uses a harmless witness end.
    sentinel = nominal + 1
    limits = [sentinel, *(last for _, _, last in candidates)]
    latest = max(limits)
    witness_end = model.new_int_var(sentinel, latest, name + '_witness_end')
    limit = model.new_int_var_from_domain(cp_model.Domain.from_values(sorted(set(limits))),
                                          name + '_witness_limit')
    model.add_element(choice, [sentinel, *(op.end for op, _, _ in candidates)], witness_end)
    model.add_element(choice, limits, limit)
    model.add(witness_end <= limit)
    model.add(start == witness_end).only_enforce_if(~normal)
    if ordinary_end is not None:
        model.add(start > ordinary_end).only_enforce_if(~normal)
    if any(op.present is not None for op, _, _ in candidates):
        model.add_element(choice, [1, *(op.present if op.present is not None else 1
                                       for op, _, _ in candidates)], 1)
    keys = tuple((op.lot_key, op.op_index) for op, _, _ in candidates)
    if hint and hint.get('status') != 'cancel':
        witness = hint.get('grace')
        key = (witness['lotKey'], witness['opIndex']) if witness else None
        if key is None or key in keys:
            index = 0 if key is None else keys.index(key) + 1
            end = sentinel if key is None else grid.at(witness['processingEnd'])
            model.add_hint(choice, index)
            model.add_hint(normal, int(index == 0))
            model.add_hint(witness_end, end)
            model.add_hint(limit, limits[index])
    return choice, keys


def _ordinary_grace_is_covered(record, maximum_delay):
    request = record['req']
    if record['status'] != 'on-time' or request.get('executed') or request.get('start') or not request.get('date'):
        return False
    first, last = nominal_window(request)
    nominal = record['start']
    return first <= nominal and nominal + maximum_delay <= last


def _add_borrow(calendar, record, operations, hint, horizon, *, pinned_witness=False):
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
    # An in-window two-wafer finish is the same occupied interval as an
    # accepted ordinary appointment. Only pinned reference witnesses retain it.
    ordinary_end = (ordinary[1] if not pinned_witness and not request.get('start')
                    and ordinary[0] <= nominal <= ordinary[1] else None)
    hint_start = grid.at(hint['start']) if hint and hint.get('status') != 'cancel' else None
    if ordinary_end is not None and hint_start is not None and ordinary[0] <= hint_start <= ordinary_end:
        hint = dict(hint, grace=None)
    candidates = _grace_candidates(operations, nominal, horizon - duration, ordinary_end)
    if not candidates and ordinary[0] == ordinary[1]:
        return
    windows = [ordinary, *((first, last) for _, first, last in candidates)]
    start = model.new_int_var_from_domain(cp_model.Domain.from_intervals(windows),
                                         record['id'] + '_start')
    choice, keys = None, ()
    if candidates:
        choice, keys = _add_grace_choice(model, grid, start, ordinary, nominal,
                                         candidates, hint, record['id'], ordinary_end)
    interval = model.new_fixed_size_interval_var(start, duration, record['id'])
    calendar.cp_intervals[record['eqp']].append(interval)
    calendar.borrows.append(_Borrow(record, start, nominal_start, nominal_end, choice, keys))
    machine = calendar.ctx['machineMap'][record['eqp']]
    machine['reserved'].remove([nominal_start, nominal_end])
    machine['borrowMs'] -= record['duration']
    if hint_start is not None and any(first <= hint_start <= last for first, last in windows):
        model.add_hint(start, hint_start)


def _appointment_references(ctx, scope):
    pm_ids = {row['id'] for row in ctx['pmRecords']}
    borrow_ids = {row['id'] for row in ctx['borrows']}
    if set(scope.movable_pm) - pm_ids or set(scope.movable_borrows) - borrow_ids:
        raise ValueError('预约邻域含未知 PM 或借机编号')
    if scope.reference is None:
        return {}, {}
    if scope.reference.get('changeovers', {}).get('inputSha256') != input_fingerprint(ctx['data']):
        raise ValueError('预约邻域参考排程的输入指纹不符')
    pm = {row['id']: row for row in scope.reference['pmRecords']}
    borrows = {row['id']: row for row in scope.reference['borrows']}
    if (pm_ids != pm.keys() or borrow_ids != borrows.keys()
            or len(pm) != len(scope.reference['pmRecords'])
            or len(borrows) != len(scope.reference['borrows'])):
        raise ValueError('预约邻域参考记录与原预约不一致')
    return pm, borrows


def _pin_ordinary_borrow(calendar, record, reference):
    if record['status'] != reference['status'] or record['eqp'] != reference['eqp']:
        raise ValueError('固定借机参考状态或设备不匹配：' + record['id'])
    if record['status'] == 'cancel':
        return
    start, end = reference['start'], reference['end']
    first, last = nominal_window(record['req'])
    if not first <= start <= last or end != start + record['duration']:
        raise ValueError('固定借机参考时段不符合原计划：' + record['id'])
    # Grid alignment is part of the reference contract even for a pinned interval.
    calendar.grid.at(start)
    calendar.grid.at(end)
    machine = calendar.ctx['machineMap'][record['eqp']]
    machine['reserved'].remove([record['start'], record['end']])
    machine['reserved'].append([start, end])
    record.update(start=start, end=end)


def _pin_grace_borrow(calendar, record, reference, operations, fixed_wip, horizon):
    evidence = reference['grace']
    key = evidence['lotKey'], evidence['opIndex']
    request = record['req']
    if (reference['status'] != 'delayed' or reference['eqp'] != record['eqp']
            or request.get('executed') or reference['end'] != reference['start'] + record['duration']):
        raise ValueError('固定借机顺延参考记录不匹配：' + record['id'])
    original_count = len(calendar.borrows)
    if record['status'] == 'cancel':
        if evidence.get('evidenceSource') != 'fixed-wip' or not request.get('start'):
            raise ValueError('固定借机参考缺少原取消预约的在制见证：' + record['id'])
        matching_wip = {record['eqp']: [row for row in fixed_wip[record['eqp']]
                                       if (row['lotKey'], row['opIndex']) == key]}
        _add_restored_borrow(calendar, record, matching_wip, reference)
    else:
        if evidence.get('evidenceSource') != 'scheduled-cp':
            raise ValueError('固定借机参考缺少原排产工序见证：' + record['id'])
        witnesses = [window for window in operations
                     if (window.operation.lot_key, window.operation.op_index) == key]
        _add_borrow(calendar, record, witnesses, reference, horizon, pinned_witness=True)
    if len(calendar.borrows) == original_count:
        calendar.model.add(False)
        return
    borrow = calendar.borrows[-1]
    calendar.model.add(borrow.start == calendar.grid.at(reference['start']))
    if borrow.restore is not None:
        calendar.model.add(borrow.restore == 1)
    elif borrow.choice_index is not None and key in borrow.choice_keys:
        calendar.model.add(borrow.choice_index == borrow.choice_keys.index(key) + 1)
    else:
        calendar.model.add(False)


def add_flexible_calendars(ctx, model, routes, grid, horizon, hint=None, *, fixed_cp_machines=None,
                           appointment_scope=None):
    """Model production windows, optionally retaining non-active appointments."""
    calendar = FlexibleCalendars(model, ctx, grid, defaultdict(list), defaultdict(list), [], [])
    pm_hint = {record['id']: record for record in (hint or {}).get('pmRecords', ())}
    borrow_hint = {record['id']: record for record in (hint or {}).get('borrows', ())}
    if ctx.get('production'):
        _add_production_appointments(calendar, pm_hint, borrow_hint)
        return calendar
    grace = ctx['options'].get('borrowTwoWaferGrace', False)
    active_pm, active_borrows = None, None
    pinned_pm, pinned_borrows = {}, {}
    if appointment_scope is not None:
        pinned_pm, pinned_borrows = _appointment_references(ctx, appointment_scope)
        active_pm, active_borrows = appointment_scope.movable_pm, appointment_scope.movable_borrows
    active_grace = grace and (appointment_scope is None or appointment_scope.allow_grace)
    pinned_grace = any(record.get('grace') and key not in active_borrows
                       for key, record in pinned_borrows.items())
    if pinned_grace and not grace:
        raise ValueError('固定借机参考含两片顺延，须启用生产两片规则以保留原见证')
    _add_maintenance(calendar, pm_hint, active_pm, pinned_pm)
    grace_requests = [row for row in ctx['borrows'] if active_grace
                      and (active_borrows is None or row['id'] in active_borrows)
                      and row['eqp'] in ctx['machineMap'] and not row['req'].get('executed')]
    maximum_delay = max((2 * (amount * MIN) for route in ctx['data']['flows'].values()
                         for step, _, amount in route if step.startswith('CP')), default=0) if grace_requests else 0
    covered = {row['id'] for row in grace_requests if _ordinary_grace_is_covered(row, maximum_delay)}
    calendar.ordinary_grace_covered = len(covered)
    need_scheduled_grace = pinned_grace or any(row['status'] != 'cancel' and row['id'] not in covered
                                               for row in grace_requests)
    operations = (_operations_by_machine(ctx, routes, grid, fixed_cp_machines)
                  if need_scheduled_grace else defaultdict(list))
    fixed_wip = defaultdict(list)
    if pinned_grace or any(row['status'] == 'cancel' and row['req'].get('start') for row in grace_requests):
        data = ctx['data']
        source_lots = observed_lots(data)
        for wip in ctx['wip']:
            task = observed_cp_task(wip, source_lots.get(wip.get('lotKey')), data.get('flows', {}))
            if task:
                fixed_wip[task['machine']].append(task)
    for record in ctx['borrows']:
        hinted = borrow_hint.get(record['id'])
        if active_borrows is not None and record['id'] not in active_borrows:
            pinned = pinned_borrows.get(record['id'])
            if pinned is not None:
                if pinned.get('grace'):
                    _pin_grace_borrow(calendar, record, pinned, operations[record['eqp']], fixed_wip, horizon)
                else:
                    _pin_ordinary_borrow(calendar, record, pinned)
            continue
        if record['status'] == 'cancel':
            if active_grace and record['eqp'] in ctx['machineMap']:
                _add_restored_borrow(calendar, record, fixed_wip, hinted)
        else:
            witnesses = operations[record['eqp']] if active_grace and record['id'] not in covered else ()
            # A narrowed neighborhood may exclude an optional exceptional
            # start from the ordinary domain. A previous grace should then
            # cease to hint this appointment, rather than install a bad hint.
            if appointment_scope is not None and not active_grace and (hinted or {}).get('grace'):
                hinted = None
            _add_borrow(calendar, record, witnesses, hinted, horizon)
    for resource in [*ctx['machines'], *ctx['chambers']]:
        resource['_blocks'] = sorted(resource['reserved'] + resource['pm'])
    return calendar
