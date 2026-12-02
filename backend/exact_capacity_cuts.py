"""Redundant CP workload cuts for the exact resource model."""

from collections import defaultdict
from dataclasses import dataclass

from ortools.sat.python import cp_model


@dataclass
class CapacityCuts:
    machine_rows: int = 0
    group_window_rows: int = 0
    removed_pairs: int = 0
    reused_assignments: int = 0
    new_assignments: int = 0
    setup_load_variables: int = 0
    calendar_load_variables: int = 0
    fixed_calendar_ticks: int = 0
    exact_flexible_occupancy: bool = True
    charges_setup: bool = True
    calendar_scope: str = 'same-modeled-appointments'


def _bounds(value):
    if isinstance(value, int):
        return value, value
    return value.proto.domain[0], value.proto.domain[-1]


def _machine_domain(value):
    if isinstance(value, int):
        return (value,)
    domain = value.proto.domain
    return tuple(code for left, right in zip(domain[::2], domain[1::2])
                 for code in range(left, right + 1))


def _overlap(start, stop, begin, end):
    return max(0, min(stop, end) - max(start, begin))


def _merge(blocks):
    merged = []
    for start, end in sorted(blocks):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged


def _fixed_blocks(machine, to_ticks):
    blocks = machine.get('_blocks')
    if blocks is None:
        blocks = machine.get('pm', []) + machine.get('reserved', [])
    return _merge((to_ticks(left), to_ticks(right)) for left, right in blocks)


def _has_gap(blocks, start, end, duration):
    for left, right in blocks:
        if start + duration <= left:
            break
        if start < right:
            start = right
    return start + duration <= end


def _affine_bounds(model, expression):
    low = high = expression.offset
    for index, coefficient in zip(expression.vars, expression.coeffs):
        bounds = model.proto.variables[index].domain
        left, right = bounds[0] * coefficient, bounds[-1] * coefficient
        low += min(left, right)
        high += max(left, right)
    return low, high


def _affine_hint(model, expression, hints):
    value = expression.offset
    for index, coefficient in zip(expression.vars, expression.coeffs):
        default = model.proto.variables[index].domain
        operand = hints.get(index, default[0] if default[0] == default[-1] else None)
        if operand is None:
            return None
        value += coefficient * operand
    return value


@dataclass(frozen=True)
class _Appointment:
    interval: object
    start: tuple
    end: tuple
    length: tuple
    literals: tuple

    @classmethod
    def from_interval(cls, model, interval):
        constraint = model.proto.constraints[interval.index]
        source = constraint.interval
        return cls(interval, _affine_bounds(model, source.start), _affine_bounds(model, source.end),
                   _affine_bounds(model, source.size), tuple(constraint.enforcement_literal))

    def min_overlap(self, begin, end):
        if self.length[0] == self.length[1]:
            duration = self.length[0]
            return min(_overlap(start, start + duration, begin, end) for start in self.start)
        return max(0, self.length[0] - max(0, begin - self.start[0]) - max(0, self.end[1] - end))


def _hint(model, var, value):
    if value is not None and not isinstance(var, int):
        model.add_hint(var, value)


def _literal_hint(model, value, hints):
    index = value if value >= 0 else -value - 1
    domain = model.proto.variables[index].domain
    raw = hints.get(index, domain[0] if domain[0] == domain[-1] else None)
    return None if raw is None else raw if value >= 0 else 1 - raw


def _presence(model, literals, hints, stats):
    if not literals:
        return 1, 1
    leaves = [model.get_bool_var_from_proto_index(index) if index >= 0 else
              ~model.get_bool_var_from_proto_index(-index - 1) for index in literals]
    values = [_literal_hint(model, index, hints) for index in literals]
    hinted = int(all(values)) if all(value is not None for value in values) else None
    if len(leaves) == 1:
        return leaves[0], hinted
    selected = model.new_bool_var('capacity_appointment_present')
    model.add_bool_and(leaves).only_enforce_if(selected)
    model.add_bool_or([~leaf for leaf in leaves]).only_enforce_if(~selected)
    _hint(model, selected, hinted)
    stats.calendar_load_variables += 1
    return selected, hinted


def _count_selected(model, expression, stop, active, hinted, stats):
    if isinstance(active, int):
        return expression if active else 0
    if isinstance(expression, int):
        return expression * active
    value = model.new_int_var(0, stop, 'capacity_appointment_load')
    model.add(value == expression).only_enforce_if(active)
    model.add(value == 0).only_enforce_if(~active)
    _hint(model, value, hinted)
    stats.calendar_load_variables += 1
    return value


def _clipped_appointment(model, booking, begin, end, hints, stats):
    if booking.end[1] <= begin or booking.start[0] >= end:
        return 0
    possible = min(end - begin, booking.length[1])
    active, hinted_active = _presence(model, booking.literals, hints, stats)
    interval = booking.interval
    proto = interval.proto
    start_hint = _affine_hint(model, proto.start, hints)
    finish_hint = _affine_hint(model, proto.end, hints)
    hinted = (_overlap(start_hint, finish_hint, begin, end)
              if start_hint is not None and finish_hint is not None else None)
    if booking.start[0] >= begin and booking.end[1] <= end:
        counted = interval.size_expr()
    elif booking.start[0] == booking.start[1] and booking.end[0] == booking.end[1]:
        counted = _overlap(booking.start[0], booking.end[0], begin, end)
    else:
        left = model.new_int_var(max(begin, booking.start[0]), max(begin, booking.start[1]), '')
        right = model.new_int_var(min(end, booking.end[0]), min(end, booking.end[1]), '')
        # Absent optional intervals need not satisfy end = start + size. Leave
        # enough room for their unused clipped value before gating the load.
        overlap_bound = max(0, min(end, booking.end[1]) - max(begin, booking.start[0]))
        counted = model.new_int_var(0, overlap_bound, 'capacity_clipped_appointment')
        model.add_max_equality(left, [interval.start_expr(), begin])
        # Negate the affine end explicitly. OR-Tools 9.12's min parser can
        # negate the variable but retain a nonzero affine offset's old sign.
        model.add_max_equality(-right, [-interval.end_expr(), -end])
        model.add_max_equality(counted, [right - left, 0])
        _hint(model, left, max(start_hint, begin) if start_hint is not None else None)
        _hint(model, right, min(finish_hint, end) if finish_hint is not None else None)
        _hint(model, counted, hinted)
        stats.calendar_load_variables += 3
    occupied_hint = 0 if hinted_active == 0 else hinted if hinted_active == 1 else None
    return _count_selected(model, counted, possible, active, occupied_hint, stats)


def _conditional_equivalences(model, var_indices):
    """Recognize existing two-way assignment channels by constraints, not names."""
    equal, reverse = {}, set()
    for row in model.proto.constraints:
        if len(row.enforcement_literal) != 1 or not row.HasField('linear'):
            continue
        linear = row.linear
        if len(linear.vars) != 1 or linear.vars[0] not in var_indices or list(linear.coeffs) != [1]:
            continue
        index, literal = linear.vars[0], row.enforcement_literal[0]
        limits = linear.domain
        if literal >= 0 and len(limits) == 2 and limits[0] == limits[1]:
            equal[index, limits[0], literal] = None
        elif literal < 0 and (len(limits) == 4 and limits[0] == cp_model.INT_MIN
                              and limits[-1] == cp_model.INT_MAX and limits[2] == limits[1] + 2):
            reverse.add((index, limits[1] + 1, -literal - 1))
    return {(index, machine): model.get_bool_var_from_proto_index(literal)
            for index, machine, literal in equal if (index, machine, literal) in reverse}


def _assignment_selector(model, assignment, code, present, existing, hint, stats):
    if isinstance(assignment, int):
        return present if present is not None else 1
    if present is None and (assignment.index, code) in existing:
        stats.reused_assignments += 1
        return existing[assignment.index, code]
    selected = model.new_bool_var('capacity_machine_selected')
    model.add(assignment == code).only_enforce_if(selected)
    if present is None:
        model.add(assignment != code).only_enforce_if(~selected)
    else:
        model.add_implication(selected, present)
        model.add(assignment != code).only_enforce_if(present, ~selected)
    _hint(model, selected, hint)
    stats.new_assignments += 1
    return selected


def _setup_load(model, operation, selected, upper, hint, stats):
    if not upper:
        return 0
    setup = operation.start - operation.block_start
    if isinstance(selected, int):
        return setup
    paid = model.new_int_var(0, upper, 'capacity_machine_setup')
    model.add(paid == setup).only_enforce_if(selected)
    model.add(paid == 0).only_enforce_if(~selected)
    _hint(model, paid, hint)
    stats.setup_load_variables += 1
    return paid


@dataclass(frozen=True)
class _ProductionLoad:
    operation: object
    duration: int
    selectors: dict

    def min_overlap(self, begin, end):
        left = _bounds(self.operation.start)[0]
        right = _bounds(self.operation.end)[1]
        return max(0, self.duration - max(0, begin - left) - max(0, right - end))


def _group_windows(model, loads, machines, fixed, appointments, windows):
    types = defaultdict(list)
    for machine in machines.values():
        if machine['available']:
            types[machine['type']].append(machine['id'])
    rows = 0
    for begin, end in windows:
        for keys in types.values():
            capacity = sum(end - begin - sum(_overlap(lo, hi, begin, end) for lo, hi in fixed[key])
                           - sum(value.min_overlap(begin, end) for value in appointments[key] if not value.literals)
                           for key in keys)
            terms, upper_work = [], 0
            for load in loads:
                choices = [load.selectors[key] for key in keys if key in load.selectors]
                required = load.min_overlap(begin, end) if choices else 0
                if required:
                    # At most one compatible machine can get this operation.
                    upper_work += required
                    if (len(choices) == len(load.selectors) and load.operation.present is None):
                        terms.append(required)
                    else:
                        terms.append(required * sum(choices))
            if terms and upper_work > capacity:
                model.add(sum(terms) <= capacity)
                rows += 1
    return rows


def add_cp_capacity_cuts(model, cp, cp_ops, machines, to_ticks, begin, end, *, processing_ticks,
                         calendar_intervals=None, hint=None, group_windows=(), charge_setup=True,
                         max_setup_ticks=None, calendar_scope='same-modeled-appointments'):
    """Tighten the existing exact CP model without altering its feasible schedules.

    ``machines`` and ``calendar_intervals`` must be the same post-replacement
    calendar records supplied to ``add_cp_resources``. A nominal appointment
    cannot appear both as a fixed interval and as a replacement interval here.
    ``processing_ticks`` gives the route's exact pure processing times.

    Only work confined by existing domains to ``[begin,end]`` contributes its
    complete span to a per-machine row. Other work may contribute a mandatory
    productive overlap to an optional group cut. A selected operation charges
    pure processing plus its actual setup duration on its selected machine.
    """
    group_windows = tuple(group_windows)
    if end <= begin or any(not begin <= left < right <= end for left, right in group_windows):
        raise ValueError('Capacity windows must have positive duration and lie within the accounting window')
    if max_setup_ticks is not None and max_setup_ticks < 0:
        raise ValueError('The known setup upper bound must be nonnegative')
    stats = CapacityCuts(charges_setup=charge_setup, calendar_scope=calendar_scope)
    cp_ops = list(cp_ops)
    machine_ids = cp.machine_indices
    by_code = {code: key for key, code in machine_ids.items()}
    machine_records = {machine['id']: machine for machine in machines}
    hint_tasks = {(task['lotKey'], task['opIndex']): task for task in (hint or {}).get('cpTasks', ())}
    hints = dict(zip(model.proto.solution_hint.vars, model.proto.solution_hint.values))
    slots = calendar_intervals or {}
    fixed = {key: _fixed_blocks(machine_records[key], to_ticks) for key in machine_ids}
    appointments = {key: [_Appointment.from_interval(model, interval) for interval in {
                        item.index: item for item in slots.get(key, ())}.values()]
                    for key in machine_ids}
    # Every mandatory appointment occupies its common overlap no matter where
    # its start is ultimately selected. Use those spans only for elimination.
    blockers = {key: _merge(fixed[key] + [(value.start[1], value.end[0]) for value in appointments[key]
                                         if not value.literals]) for key in machine_ids}
    assignments = [cp.machine_assignment(operation.lot_key, operation.op_index) for operation in cp_ops]
    to_reuse = {assignment.index for assignment, operation in zip(assignments, cp_ops)
                if not isinstance(assignment, int) and operation.present is None}
    existing = _conditional_equivalences(model, to_reuse) if to_reuse else {}
    terms = defaultdict(list)
    loads = []
    for operation, assignment in zip(cp_ops, assignments):
        key = operation.lot_key, operation.op_index
        task = hint_tasks.get(key)
        duration = processing_ticks[key]
        if type(duration) is not int or duration <= 0:
            raise ValueError('Capacity cuts require positive integer CP processing times')
        first, last = _bounds(operation.block_start)[0], _bounds(operation.end)[1]
        contained = first >= begin and last <= end
        setup_upper = max(0, _bounds(operation.start)[1] - first) if charge_setup else 0
        if max_setup_ticks is not None:
            setup_upper = min(setup_upper, max_setup_ticks)
        choices = {}
        for code in _machine_domain(assignment):
            machine = by_code[code]
            if not _has_gap(blockers[machine], first, last, duration):
                stats.removed_pairs += 1
                if isinstance(assignment, int):
                    model.add(False if operation.present is None else operation.present == 0)
                elif operation.present is None:
                    model.add(assignment != code)
                else:
                    model.add(assignment != code).only_enforce_if(operation.present)
                continue
            if not contained and not group_windows:
                continue
            known = int(task['machine'] == machine) if task is not None else None
            selected = _assignment_selector(model, assignment, code, operation.present, existing, known, stats)
            choices[machine] = selected
            if contained:
                prep = (to_ticks(task['start']) - to_ticks(task['blockStart']) if known else 0) if known is not None else None
                terms[machine].append(duration * selected + _setup_load(model, operation, selected, setup_upper, prep, stats))
        if choices:
            loads.append(_ProductionLoad(operation, duration, choices))

    for machine, work in terms.items():
        unavailable = sum(_overlap(left, right, begin, end) for left, right in fixed[machine])
        reserved = [_clipped_appointment(model, booking, begin, end, hints, stats)
                    for booking in appointments[machine]]
        model.add(sum(work) + sum(reserved) <= end - begin - unavailable)
        stats.machine_rows += 1
        stats.fixed_calendar_ticks += unavailable
    if group_windows:
        stats.group_window_rows = _group_windows(model, loads, machine_records, fixed, appointments, group_windows)
    return stats
