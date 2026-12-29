"""Finite route and calendar domains for the complete monthly objectives."""

from dataclasses import dataclass
from bisect import bisect_right
from itertools import accumulate
from math import isfinite

from changeovers import REFERENCE_MINUTES
from exact_route_bounds import derive_monthly_route_bounds
from scheduler import DAY, HOUR, MIN, local_day, parse_date


@dataclass(frozen=True)
class PrefixDomain:
    cutoff: int
    horizon: int
    calendar_end: int
    release_end: int
    grace_end_upper: int
    longest_route: int


def prefix_domain(ctx, grid, operation_duration):
    """Bound all finite obligations and certify that every route can resume later."""
    data, start = ctx['data'], ctx['start']
    if any(lot.get('unscheduledReason') or not any(step.startswith('CP') or step == 'BAKE'
                                                  for step, _, _ in lot['ops']) for lot in ctx['lots']):
        raise ValueError('月内前缀只支持有完整合格路线且包含资源操作的可计分 Lot')
    fixed_end = max((end for resource in (*ctx['machines'], *ctx['chambers'])
                     for _, end in resource['_blocks']), default=start)
    pm_end = max((local_day(parse_date(row['over'])) + DAY for row in data.get('pm') or ()), default=start)
    ordinary = []
    borrow_durations = []
    for row in data.get('borrow') or ():
        duration = row['hours'] * HOUR
        borrow_durations.append(duration)
        if row.get('start'):
            ordinary.append(parse_date(row['start']) + duration)
        elif row.get('date'):
            ordinary.append(local_day(parse_date(row['date'])) + 15 * HOUR + duration)
    borrow_end = max(ordinary, default=start)
    calendar_end = max(start, fixed_end, pm_end, borrow_end)
    max_wafer_minutes = max((amount for lot in ctx['lots'] for step, _, amount in lot['ops']
                             if step.startswith('CP')), default=0)
    # A generated grace witness can run at most two wafer times past its
    # nominal start. A fixed WIP witness cannot finish after fixed_end.
    grace_end = max(borrow_end + 2 * max_wafer_minutes * MIN,
                    fixed_end + max(borrow_durations, default=0)) if ordinary else calendar_end
    release_end = max([start, *(lot['ready'] for lot in ctx['lots'])])
    cutoff = grid.first_at_or_after(max(ctx['monthEnd'], calendar_end, release_end, grace_end))
    setup_minutes = REFERENCE_MINUTES + max([REFERENCE_MINUTES, *((data.get('cardSetupMinutes') or {}).values())])
    longest = max([0, *(sum(operation_duration(lot, step, amount)
                           + (setup_minutes * MIN if step.startswith('CP') else 2 * HOUR if step == 'BAKE' else 0)
                           for step, _, amount in lot['ops']) for lot in ctx['lots'])])
    if not all(isfinite(value) for value in (calendar_end, release_end, grace_end, longest)):
        raise ValueError('月内前缀要求有限的释放、资源占用和工艺时长')
    tail = grid.duration(longest)
    return PrefixDomain(cutoff, cutoff + tail, grid.first_at_or_after(calendar_end),
                        grid.first_at_or_after(release_end), grid.first_at_or_after(grace_end), tail)


def _on_time(model, finish, present, cutoff, name):
    on_time = model.new_bool_var(name + '_monthly')
    model.add(finish < cutoff).only_enforce_if(on_time)
    if present is None:
        model.add(finish >= cutoff).only_enforce_if(~on_time)
    else:
        model.add_implication(on_time, present)
        model.add(finish >= cutoff).only_enforce_if(present, ~on_time)
    return on_time


def add_prefix_routes(model, ctx, grid, domain, operation_type, operation_duration):
    """Retain resource starts strictly before the cutoff and all attached QTIME."""
    routes, monthly = {}, {}
    for lot in ctx['lots']:
        key = lot['key']
        earliest = previous_end = grid.at(lot['ready'])
        previous_presence = None
        route = []
        for index, (step, recipe, amount) in enumerate(lot['ops']):
            name = '%s_%d_prefix' % (key, index)
            duration = grid.duration(operation_duration(lot, step, amount))
            if step != 'QTIME1':
                earliest = max(earliest, 0)
            start = model.new_int_var(earliest, domain.horizon - duration, name + '_start')
            end = model.new_int_var(earliest + duration, domain.horizon, name + '_end')
            model.add(end == start + duration)
            block = start
            if step == 'QTIME1':
                present = previous_presence
                equality = model.add(start == previous_end)
                if present is not None:
                    equality.only_enforce_if(present)
            else:
                present = model.new_bool_var(name + '_retained')
                if previous_presence is not None:
                    model.add_implication(present, previous_presence)
                if step.startswith('CP'):
                    block = model.new_int_var(earliest, domain.horizon - duration, name + '_prep')
                    model.add(block <= start)
                model.add(block >= previous_end).only_enforce_if(present)
                model.add(block < domain.cutoff).only_enforce_if(present)
            route.append(operation_type(key, index, lot['allowedTypes'], step, recipe, amount,
                                        block, start, end, present))
            earliest, previous_end, previous_presence = earliest + duration, end, present
        routes[key] = route
        monthly[key] = _on_time(model, previous_end, previous_presence, grid.at(ctx['monthEnd']), key)
    return routes, monthly


def tighten_monthly_prefix(model, ctx, routes, monthly, grid, minimum_wafers=None):
    """Apply immutable-calendar windows only to Lots completed in the month."""
    windows = derive_monthly_route_bounds(ctx, grid)
    for key in windows.infeasible_lots:
        model.add(monthly[key] == 0)
    for (key, index), (block_low, _, start_low, start_high) in windows.timing_windows.items():
        op = routes[key][index]
        when = monthly[key]
        model.add_linear_constraint(op.start, start_low, start_high).only_enforce_if(when)
        if op.step.startswith('CP'):
            model.add(op.block_start >= block_low).only_enforce_if(when)
    stats = dict(windowOperations=len(windows.timing_windows), individuallyLateLots=len(windows.infeasible_lots))
    if minimum_wafers is not None:
        quantities = {lot['key']: lot['wafer'] for lot in ctx['lots']}
        missed_wafers = sum(quantities.values()) - minimum_wafers
        if missed_wafers < 0:
            model.add(False)
        max_missed = bisect_right(list(accumulate(sorted(quantities.values()))), missed_wafers)
        required_count = len(quantities) - max_missed
        model.add(sum(monthly.values()) >= required_count)
        individually_required = [key for key, quantity in quantities.items() if quantity > missed_wafers]
        for key in individually_required:
            model.add(monthly[key] == 1)
        stats.update(requiredMonthlyLots=required_count, individuallyRequiredLots=len(individually_required))
    return stats
