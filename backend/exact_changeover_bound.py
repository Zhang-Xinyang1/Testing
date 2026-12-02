"""Lower-bound CP changeovers conditional on every scorable lot finishing in month.

First occurrences of distinct machine/recipe pairs are a relaxation of counted
changeovers. An introduction can be free at machine initialization, before the
month, or after a fixed event whose recipe is unknown. Capacity and assignment
relaxations lower-bound how many pairs the required pure CP work needs.
"""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from math import ceil, floor, isfinite

from input_rules import flow_product, resolve_wip, row_key
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import (DAY, HOUR, MIN, _parse_route, groups, initialize_resources,
                       input_fingerprint, parse_date)


@dataclass(frozen=True)
class _Work:
    release: int
    deadline: int
    duration: int
    machines: int


def _merged(intervals):
    merged = []
    for left, right in sorted(intervals):
        if right <= left:
            continue
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


def _free_spans(blocks, start, horizon):
    cursor = 0
    result = []
    # Shrink fixed reservations inward and extend the enclosing month outward.
    for left, right in _merged((max(0, ceil(left - start)), min(horizon, floor(right - start)))
                               for left, right in blocks):
        if cursor < left:
            result.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < horizon:
        result.append((cursor, horizon))
    return result


def _machines(data, start, horizon):
    ctx = dict(data=data, start=start, wip=data['wip'], machineMap={}, machines=[], eqpByType={}, chambers=[])
    initialize_resources(ctx)
    by_id = ctx['machineMap']
    # These appointments are fixed in the original domain. Optional, delayed
    # or movable bookings are deliberately ignored.
    for field in ('pm', 'borrow'):
        for row in data.get(field) or []:
            resource = by_id.get(row['eqp'])
            if resource is not None and row.get('start') and (field == 'pm' or row.get('executed')):
                begin = parse_date(row['start'])
                resource['reserved'].append((begin, begin + row['hours'] * HOUR))
    machines = ctx['machines']
    return machines, [_free_spans(machine['reserved'], start, horizon) if machine['available'] else []
                      for machine in machines]


def _machine_masks(data, machines):
    restriction = dedicated_card_types(data)
    denied = {(row['eqp'], row['recipe']) for row in data.get('constraints') or []}
    machine_groups = defaultdict(int)
    for i, machine in enumerate(machines):
        machine_groups[machine['type']] |= 1 << i
    eligibility = {}
    for row in data.get('recipes') or []:
        recipe = row['recipe']
        eligibility[recipe] = sum(
            1 << i for i, machine in enumerate(machines)
            if machine['available'] and (machine['id'], recipe) not in denied
            and any(card_type_allows(restriction, card, machine['type']) for card in row['cards'])
        )
    return dict(machine_groups), eligibility


def _indices(mask):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _required_work(data, start, horizon, free, group_masks, eligibility, *, operations=None):
    work = defaultdict(list)
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    wafers = 0
    for index, lot in enumerate(data.get('lots') or ()):
        if row_key(index) in excluded:
            continue
        quantity = lot[3]
        if not (type(quantity) in (int, float) and isfinite(quantity) and quantity > 0 and int(quantity) == quantity):
            raise ValueError('Full-delivery bound requires positive integral lot quantities')
        route = _parse_route(data, flow_product(lot[0], lot[1], flows))
        if not route:
            raise ValueError('Full-delivery bound requires a route for each scorable lot')
        wafers += int(quantity)
        allowed = sum(group_masks.get(group, 0) for group in groups(lot[2]))
        stages = []
        for step, recipe, amount in route:
            if step.startswith('CP') and recipe and recipe in eligibility:
                stages.append((recipe, floor(amount * MIN * quantity), True))
            elif step == 'BAKE':
                stages.append((None, floor((amount + 2) * HOUR), True))
            elif step == 'QTIME1':
                stages.append((None, floor(amount * MIN), False))
            else:
                raise ValueError('Full-delivery bound encountered an unknown route operation or CP recipe')
        if any(duration < 0 for _, duration, _ in stages):
            raise ValueError('Full-delivery bound encountered a negative route duration')
        first = floor(parse_date(lot[4]) - start)
        last = horizon - sum(duration for _, duration, _ in stages)
        for op_index, (recipe, duration, uses_resource) in enumerate(stages):
            if uses_resource:
                # A leading QTIME can run before the planning origin. The
                # CP/BAKE operations themselves still need an open resource.
                first = max(0, first)
            last += duration
            if recipe is not None:
                options = sum(
                    1 << i for i in _indices(allowed & eligibility[recipe])
                    if any(max(first, left) + duration <= min(last, right) for left, right in free[i])
                )
                if not options:
                    raise ValueError('Full delivery is infeasible even in the optimistic CP capacity relaxation')
                row = _Work(first, last, duration, options)
                work[recipe].append(row)
                if operations is not None:
                    operations[row_key(index), op_index] = (recipe, row)
            first += duration
    return dict(work), wafers


def _fixed_recipe_events(machines, start, end, used_machines):
    forced = defaultdict(int)
    before_month = set()
    initial_free = unknown_free = future = 0
    for i, machine in enumerate(machines):
        has_before = has_counted_period = False
        for event in machine['wip']:
            begin, finish = parse_date(event['start']), parse_date(event['end'])
            if finish < start:
                continue
            if begin >= end:
                future += 1
                continue
            has_counted_period = True
            has_before |= begin < start
            recipe = event.get('recipe')
            if not recipe:
                # An unknown recipe can hide at most one next first entry.
                unknown_free += 1
                continue
            forced[recipe] |= 1 << i
            if begin < start:
                before_month.add((i, recipe))
        if not has_before and (has_counted_period or used_machines & (1 << i)):
            initial_free += 1
    return forced, {
        'firstCountedEventFreeAllowance': initial_free,
        'knownMachineRecipesBeforeMonth': len(before_month),
        'unknownFixedRecipeEventAllowance': unknown_free,
        'fixedCpWipStartsAtOrAfterMonthEnd': future,
    }


def _processing_capacity(jobs, free, machine):
    eligible = [job for job in jobs if job.machines & (1 << machine)]
    windows = _merged((job.release, job.deadline) for job in eligible)
    capacity = sum(
        max(0, min(right, end) - max(left, begin))
        for left, right in windows for begin, end in free[machine]
    )
    # Loads are measured in relaxed duration units on both sides. No
    # machine can carry more of those units than all its eligible jobs.
    return min(capacity, sum(job.duration for job in eligible))


def _region_bound(jobs, free, forced, mask):
    mandatory = [job for job in jobs if (job.machines & mask) == job.machines]
    demand = sum(job.duration for job in mandatory)
    capacities = {i: _processing_capacity(mandatory, free, i) for i in _indices(mask)}
    existing = sum(capacities[i] for i in _indices(mask & forced))
    additions = sorted((capacities[i] for i in _indices(mask & ~forced)), reverse=True)
    remaining = max(0, demand - existing)
    needed = 0
    for capacity in additions:
        if remaining <= 0:
            break
        remaining -= capacity
        needed += 1
    if remaining > 0:
        raise ValueError('Full delivery exceeds optimistic CP recipe processing capacity')
    if any((job.machines & forced) == 0 for job in mandatory):
        needed = max(needed, 1)
    return {
        'machineIndices': list(_indices(mask)),
        'requiredOperationCount': len(mandatory),
        'pureWorkLowerMs': demand,
        'alreadyForcedRecipeCapacityUpperMs': existing,
        'additionalMachineCapacityUpperMs': additions,
        'additionalMachinesLowerBound': needed,
    }


def _recipe_occurrences(jobs, free, forced, group_masks):
    universe = (1 << len(free)) - 1
    group_masks = tuple(group_masks)

    @lru_cache(maxsize=None)
    def region(mask):
        return _region_bound(jobs, free, forced, mask)

    @lru_cache(maxsize=None)
    def machine_mask(group_set):
        return sum(group_masks[i] for i in _indices(group_set))

    @lru_cache(maxsize=None)
    def partition(group_set):
        best = (region(machine_mask(group_set))['additionalMachinesLowerBound'], (machine_mask(group_set),))
        anchor = group_set & -group_set
        subset = (group_set - 1) & group_set
        while subset:
            if subset & anchor:
                left, right = partition(subset), partition(group_set ^ subset)
                if left[0] + right[0] > best[0]:
                    best = (left[0] + right[0], left[1] + right[1])
            subset = (subset - 1) & group_set
        return best

    best_additional = region(universe)['additionalMachinesLowerBound']
    best_masks = (universe,)
    if group_masks and len(group_masks) <= 8:
        value, masks = partition((1 << len(group_masks)) - 1)
        if value > best_additional:
            best_additional, best_masks = value, masks
    else:
        value = sum(region(mask)['additionalMachinesLowerBound'] for mask in group_masks)
        if value > best_additional:
            best_additional, best_masks = value, group_masks

    # A job's compatible subset may be narrower than its nominal machine
    # groups. Such subsets supply alternative bounds, not additive ones.
    for mask in sorted({job.machines for job in jobs}):
        value = region(mask)['additionalMachinesLowerBound']
        if value > best_additional:
            best_additional, best_masks = value, (mask,)
    return {
        'requiredOperationCount': len(jobs),
        'fixedMachineRecipeOccurrences': forced.bit_count(),
        'additionalMachinesLowerBound': best_additional,
        'distinctMachineRecipesLowerBound': forced.bit_count() + best_additional,
        'disjointCapacityWitnesses': [region(mask) for mask in best_masks],
    }


def full_delivery_changeover_bound(data):
    """Return unconditional-over-calendars M and A bounds at full delivery.

    Every positive-quantity scorable lot is required to finish strictly within
    the month. Eligibility, pure work, route timing and hard fixed reservations
    constrain the covering relaxation. The capacity cover allows divisible
    workload and omits setup durations and movable appointments.
    """
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    end = start + data['meta']['days'] * DAY
    horizon = ceil(end - start)
    machines, free = _machines(data, start, horizon)
    platforms, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon, free, platforms, eligibility)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    forced, openings = _fixed_recipe_events(machines, start, end, used)
    recipes = {
        recipe: _recipe_occurrences(work.get(recipe, ()), free, forced.get(recipe, 0), platforms.values())
        for recipe in sorted(work.keys() | forced.keys())
    }
    touches = sum(result['distinctMachineRecipesLowerBound'] for result in recipes.values())
    free_touches = (openings['firstCountedEventFreeAllowance'] + openings['knownMachineRecipesBeforeMonth']
                    + openings['unknownFixedRecipeEventAllowance'])
    lower = max(0, touches - free_touches)
    return {
        'inputSha256': input_fingerprint(data),
        'scope': 'complete-production-domain-at-full-monthly-delivery',
        'requiredMonthlyWafers': wafers,
        'monthlyChangeoversLowerBound': lower,
        'wholeChangeoversLowerBound': lower,
        'wholeEqualsMonthlyAtFullDelivery': openings['fixedCpWipStartsAtOrAfterMonthEnd'] == 0,
        'distinctMachineRecipesLowerBound': touches,
        **openings,
        'unaccountedFreeIntroductionsUpperBound': free_touches,
        'relaxedTimeUnit': 'outward-rounded-millisecond-capacities',
        'recipeWitnesses': recipes,
    }
