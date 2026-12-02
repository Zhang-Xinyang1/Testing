"""Admissible operation domains for mandatory completion before month end."""

from dataclasses import dataclass

from exact_upper_bound import BAKE_COOLDOWN, _availability, _calendar, _latest_fit, _merged
from scheduler import HOUR, MIN, gap


@dataclass
class MonthlyRouteBounds:
    timing_windows: dict
    latest_release: dict
    resource_windows: dict
    infeasible_lots: tuple


@dataclass
class _Stage:
    release_duration: int
    occupied_duration: int
    first_preparation: int
    first_start: int
    first_on_resource: dict


def _forward(lot, grid, first_day, deadline, cp_choices, chambers, fixed):
    current = grid.at(lot['ready'])
    cooldown = grid.duration(BAKE_COOLDOWN)
    eligible_types = lot['allowedTypes']
    stages = []
    for step, recipe, amount in lot['ops']:
        if step == 'QTIME1':
            duration = grid.duration(amount * MIN)
            stage = _Stage(duration, duration, current, current, {})
        else:
            if step == 'BAKE':
                duration = grid.duration((amount + 2) * HOUR)
                occupied = duration + cooldown
                resources = chambers
            elif step.startswith('CP'):
                duration = grid.duration(amount * MIN * lot['wafer'])
                occupied = duration
                by_type = cp_choices.get(recipe, {})
                resources = [resource for group in eligible_types for resource in by_type.get(group, ())]
            else:
                raise ValueError('Unsupported operation in monthly route bounds: ' + step)
            if not resources:
                return None
            earliest = max(first_day, current)
            first_on_resource = {resource: gap(fixed[resource], earliest, occupied, presorted=True)
                                 for resource in resources}
            stage = _Stage(duration, occupied, earliest, min(first_on_resource.values()), first_on_resource)
        current = stage.first_start + stage.release_duration
        if current > deadline:
            return None
        stages.append(stage)
    return stages


def _backward(stages, deadline, fixed):
    last_release = deadline
    records = []
    for index in range(len(stages) - 1, -1, -1):
        stage = stages[index]
        last_start = last_release - stage.release_duration
        resource_windows = {}
        if stage.first_on_resource:
            # BAKE may release the lot inside the month while cooldown
            # continues. The immutable calendar still blocks all 28 hours.
            last_resource_end = last_start + stage.occupied_duration
            for resource, first_start in stage.first_on_resource.items():
                last = _latest_fit(fixed[resource], last_resource_end, stage.occupied_duration)
                if first_start <= last:
                    resource_windows[resource] = first_start, last
            if not resource_windows:
                return None
            first_start = min(window[0] for window in resource_windows.values())
            last_start = max(window[1] for window in resource_windows.values())
        else:
            first_start = stage.first_start
        if first_start > last_start:
            return None
        window = stage.first_preparation, last_start, first_start, last_start
        records.append((index, window, last_start + stage.release_duration, resource_windows))
        last_release = last_start
    return records


def derive_monthly_route_bounds(ctx, grid, required_lots=None):
    """Compute windows in solver ticks for individually mandatory lot routes.

    The relaxation uses fixed WIP, downtime, fixed PM, and executed borrowing.
    Each pass may choose any eligible machine and card or any RUN chamber.
    Ignore setup time, other production and movable calendar commitments.
    A missing route or one infeasible in this relaxation is enough to rule
    out mandatory monthly completion on the supplied grid. ``required_lots``
    restricts the calculation to selected routes. Resource windows are
    envelopes and can contain interior gaps blocked by immutable intervals.
    """
    data, origin = ctx['data'], ctx['start']
    machines, chambers, reservations, _ = _calendar(data, origin, keep_accepted_borrows=False)
    fixed = {resource: _merged(blocks, grid) for resource, blocks in reservations.items()}
    cp_choices = _availability(data, machines)
    chamber_ids = [row['id'] for row in chambers]
    first_day = grid.at(origin)
    deadline = grid.at(ctx['monthEnd']) - 1
    windows, latest_release, resource_windows, infeasible = {}, {}, {}, []
    for lot in ctx['lots']:
        key = lot['key']
        if required_lots is not None and key not in required_lots:
            continue
        if not lot['ops'] or lot.get('unscheduledReason'):
            infeasible.append(key)
            continue
        forward = _forward(lot, grid, first_day, deadline, cp_choices, chamber_ids, fixed)
        backward = None if forward is None else _backward(forward, deadline, fixed)
        if backward is None:
            infeasible.append(key)
            continue
        for index, window, release, by_resource in backward:
            op_key = key, index
            windows[op_key] = window
            latest_release[op_key] = release
            resource_windows[op_key] = by_resource
    return MonthlyRouteBounds(windows, latest_release, resource_windows, tuple(infeasible))
