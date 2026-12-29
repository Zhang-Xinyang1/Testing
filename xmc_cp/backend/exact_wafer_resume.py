"""CP-SAT wafer-aligned pauses on a Lot's selected machine."""
from collections import defaultdict
from dataclasses import dataclass

from exact_cp_resources import _combined_reservations
from scheduler import HOUR, MIN


@dataclass(frozen=True)
class WaferPause:
    active: object
    start: object
    end: object
    duration: object


def _bounds(value):
    return (value, value) if isinstance(value, int) else (value.proto.domain[0], value.proto.domain[-1])


def _bookings(calendar, grid):
    by_machine = defaultdict(list)
    for entry in calendar.maintenance:
        duration = grid.duration(entry.record['hours'] * HOUR)
        for machine in entry.record['resources']:
            if machine in calendar.ctx['machineMap']:
                by_machine[machine].append((entry.start, duration, entry.record['id']))
    for entry in calendar.borrows:
        by_machine[entry.record['eqp']].append((entry.start, grid.duration(entry.record['duration']), entry.record['id']))
    return by_machine


def _orders(model, bookings, known):
    """Encode the relative order once per machine, sharing it across all Lots."""
    order = {}
    for i, (left, left_duration, left_id) in enumerate(bookings):
        for j in range(i + 1, len(bookings)):
            right, right_duration, right_id = bookings[j]
            if _bounds(left)[1] + left_duration <= _bounds(right)[0]:
                pair = True, False
            elif _bounds(right)[1] + right_duration <= _bounds(left)[0]:
                pair = False, True
            else:
                earlier = model.new_bool_var('wafer_calendar_order')
                model.add(left + left_duration <= right).only_enforce_if(earlier)
                model.add(right + right_duration <= left).only_enforce_if(~earlier)
                if left_id in known and right_id in known:
                    model.add_hint(earlier, int(known[left_id][0] < known[right_id][0]))
                pair = earlier, ~earlier
            order[i, j], order[j, i] = pair
    return order


def add_wafer_pauses(model, operations, cp, calendar, grid, hint=None):
    """Split production only at active PM or borrow boundaries, without machine transfers.

    The CP predecessor chain retains the full Lot-step envelope. Within that
    envelope every gap contains a booking and, at most, the remainder of one
    wafer's time before the booking. Wafer counts before each pause are exact.
    """
    by_machine = _bookings(calendar, grid)
    known = {row['id']: (grid.at(row['start']), grid.at(row['end']))
             for key in ('borrows', 'pmRecords') for row in (hint or {}).get(key, ()) if row.get('start') is not None}
    hinted_tasks = {(row['lotKey'], row['opIndex']): row for row in (hint or {}).get('cpTasks', ())}
    orders = {}
    for machine, bookings in by_machine.items():
        fixed = _combined_reservations(cp._machines[cp.machine_indices[machine]], grid.at)
        # The movable reservations must still respect each other and fixed WIP.
        intervals = list(calendar.cp_intervals[machine])
        intervals.extend(model.new_fixed_size_interval_var(a, b - a, '')
                         for a, b in fixed)
        model.add_no_overlap(intervals)
        orders[machine] = _orders(model, bookings, known)

    splits = []
    machine_ids = {index: name for name, index in cp.machine_indices.items()}
    for op in operations:
        unit = grid.duration(op.minutes * MIN)
        machine_var = cp.machine_assignment(op.lot_key, op.op_index)
        task = hinted_tasks.get((op.lot_key, op.op_index))
        chosen_indices = (machine_var,) if isinstance(machine_var, int) else [
            index for index in machine_ids
            if any(lo <= index <= hi for lo, hi in zip(machine_var.proto.domain[::2],
                                                       machine_var.proto.domain[1::2]))
        ]
        pauses = []
        for index in chosen_indices:
            machine = machine_ids[index]
            bookings = by_machine[machine]
            if not bookings:
                continue
            selected = 1
            if not isinstance(machine_var, int):
                selected = model.new_bool_var('wafer_machine')
                model.add(machine_var == index).only_enforce_if(selected)
                model.add(machine_var != index).only_enforce_if(~selected)
                if task:
                    model.add_hint(selected, int(task['machine'] == machine))
            machine_pauses = {}
            for i, (begin, duration, identity) in enumerate(bookings):
                if _bounds(begin)[1] + duration <= _bounds(op.block_start)[0] or _bounds(begin)[0] >= _bounds(op.end)[1]:
                    continue
                before = model.new_bool_var('wafer_before')
                after = model.new_bool_var('wafer_after')
                model.add(op.end <= begin).only_enforce_if(before)
                model.add(op.block_start >= begin + duration).only_enforce_if(after)
                continuous_hint = bool(task and identity in known and not task.get('processingSegments'))
                if continuous_hint:
                    use_machine = task['machine'] == machine
                    model.add_hint(before, int(use_machine and grid.at(task['end']) <= known[identity][0]))
                    model.add_hint(after, int(use_machine and grid.at(task['blockStart']) >= known[identity][1]))
                if op.wafers == 1:
                    model.add(before + after == selected)
                    continue
                pause = model.new_bool_var('wafer_pause')
                model.add(before + after + pause == selected)
                tail = model.new_int_var(0, unit - 1, '')
                gap = model.new_int_var(0, duration + unit - 1, '')
                model.add(gap == duration + tail).only_enforce_if(pause)
                model.add(gap == 0).only_enforce_if(~pause)
                model.add(tail == 0).only_enforce_if(~pause)
                gap_start = model.new_int_var(_bounds(begin)[0] - unit + 1, _bounds(begin)[1], '')
                model.add(gap_start == begin - tail)
                gap_end = model.new_int_var(_bounds(begin)[0] + duration, _bounds(begin)[1] + duration, '')
                model.add(gap_end == begin + duration)
                model.add(op.start + unit <= gap_start).only_enforce_if(pause)
                model.add(op.end >= gap_end + unit).only_enforce_if(pause)
                if continuous_hint:
                    model.add_hint(pause, 0)
                    model.add_hint(tail, 0)
                    model.add_hint(gap, 0)
                    model.add_hint(gap_start, known[identity][0])
                    model.add_hint(gap_end, known[identity][1])
                record = WaferPause(pause, gap_start, gap_end, gap)
                pauses.append(record)
                machine_pauses[i] = record
                splits.append(pause)
            for i, record in machine_pauses.items():
                preceding = []
                for j, other in machine_pauses.items():
                    if i == j:
                        continue
                    order = orders[machine][j, i]
                    if order is True:
                        preceding.append(other.duration)
                    elif order is not False:
                        used = model.new_int_var(0, _bounds(other.duration)[1], '')
                        model.add(used == other.duration).only_enforce_if(order)
                        model.add(used == 0).only_enforce_if(~order)
                        preceding.append(used)
                wafers = model.new_int_var(1, op.wafers - 1, '')
                model.add(record.start == op.start + unit * wafers + sum(preceding)).only_enforce_if(record.active)
        model.add(op.end == op.start + unit * op.wafers + sum(p.duration for p in pauses))
        op.pauses = tuple(pauses)
    return sum(splits)
