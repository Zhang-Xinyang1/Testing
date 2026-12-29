"""Admissible production-wide bound on wafers completed inside the month."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from math import ceil, gcd, isfinite
from time import monotonic

from borrow_rules import nominal_window
from changeovers import REFERENCE_MINUTES
from input_rules import flow_product, resolve_wip, row_key
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import (DAY, HOUR, MIN, _parse_route, calendar_snapshot, gap, groups,
                       initialize_resources, local_day, parse_date)


BAKE_COOLDOWN = 2 * HOUR
BAKE_BATCH_SIZE = 4


@dataclass(frozen=True)
class _Load:
    duration: int
    first_start: int
    last_end: int

    def in_window(self, begin, end):
        # Work before and after the window cannot exceed the time available
        # on either side inside the activity's feasible envelope.
        return max(0, self.duration - max(0, begin - self.first_start) - max(0, self.last_end - end))


@dataclass(frozen=True)
class _Lot:
    quantity: int
    release: float
    route: list


class _Clock:
    def __init__(self, origin, instants, durations):
        self.origin = origin
        quantum = 0
        for instant in instants:
            quantum = gcd(quantum, round((instant - origin) * 1000))
        for duration in durations:
            micros = round(duration * 1000)
            if abs(micros / 1000 - duration) > 1e-7 or (duration > 0 and micros <= 0):
                raise ValueError('Production duration is outside the supported integer-microsecond clock')
            quantum = gcd(quantum, micros)
        self.quantum = quantum or 1

    def at(self, instant):
        return self.duration(instant - self.origin)

    def duration(self, duration):
        ticks, remainder = divmod(round(duration * 1000), self.quantum)
        if remainder:
            raise ValueError('Production calendar is outside the bound clock')
        return ticks


def _calendar(data, start, keep_accepted_borrows):
    ctx = dict(data=data, start=start, wip=data['wip'], machineMap={},
               machines=[], eqpByType={}, chambers=[])
    initialize_resources(ctx)
    machines = [row for row in ctx['machines'] if row['available']]
    chambers = [row for row in ctx['chambers'] if row['available']]
    resources = machines + chambers
    fixed = {row['id']: [tuple(block) for block in row['reserved']] for row in resources}
    mandatory_windows = defaultdict(list)
    by_equipment = defaultdict(list)
    for resource in resources:
        by_equipment[resource['eqp']].append(resource['id'])
    for row in data.get('pm') or []:
        duration = row['hours'] * HOUR
        for resource in by_equipment[row['eqp']]:
            if row.get('start'):
                begin = parse_date(row['start'])
                fixed[resource].append((begin, begin + duration))
            else:
                early = local_day(parse_date(row['early'])) + 8 * HOUR
                over = local_day(parse_date(row['over'])) + DAY
                mandatory_windows[resource].append((duration, early, over))
    for row in data.get('borrow') or []:
        if row.get('executed') and row.get('start') and row['eqp'] in fixed:
            begin = parse_date(row['start'])
            fixed[row['eqp']].append((begin, begin + row['hours'] * HOUR))
    if keep_accepted_borrows:
        nominal, problems = calendar_snapshot(data)
        if problems:
            raise ValueError('Cannot retain accepted borrow appointments for this source calendar')
        grace_limit = max([0] + [
            amount * 2 * MIN for route in (data.get('flows') or {}).values()
            for step, _, amount in route if step.startswith('CP')])
        for record in nominal:
            if (record['status'] != 'on-time' or record['req'].get('executed')
                    or record['eqp'] not in fixed):
                continue
            first, last = nominal_window(record['req'])
            # Keep these accepted reservations without constraining the
            # original nominal time. The latest endpoint allows any possible
            # two-wafer processing remainder on a scheduled CP operation.
            last = max(last, record['start'] + grace_limit) + record['duration']
            mandatory_windows[record['eqp']].append((record['duration'], first, last))
    return machines, chambers, fixed, mandatory_windows


def _lots(data):
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    for index, row in enumerate(data.get('lots') or []):
        if row_key(index) in excluded:
            continue
        product = flow_product(row[0], row[1], flows)
        route = _parse_route(data, product)
        if not route:
            continue
        quantity = int(row[3])
        if quantity != row[3] or quantity <= 0:
            raise ValueError('Wafer bound requires a positive integer lot quantity')
        platform = tuple(groups(row[2]))
        stages = []
        for step, recipe, amount in route:
            if step.startswith('CP'):
                stages.append(('cp', recipe, amount * MIN * quantity, platform))
            elif step == 'BAKE':
                stages.append(('bake', recipe, (amount + 2) * HOUR, ()))
            elif step == 'QTIME1':
                stages.append(('qtime', recipe, amount * MIN, ()))
            else:
                raise ValueError('Wafer bound received an unknown production stage')
        yield _Lot(quantity, parse_date(row[4]), stages)


def _availability(data, machines):
    recipes = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    restrictions = dedicated_card_types(data)
    available = {}
    for recipe, cards in recipes.items():
        candidates = defaultdict(list)
        for machine in machines:
            group = machine['type']
            if (machine['id'], recipe) not in forbidden and any(
                    card_type_allows(restrictions, card, group) for card in cards):
                candidates[group].append(machine['id'])
        available[recipe] = candidates
    return available


def _latest_fit(blocks, end, duration):
    for left, right in reversed(blocks):
        if right <= end - duration:
            break
        if left < end:
            end = left
    return end - duration


def _optimistic_loads(lot, clock, month, available, ovens, fixed):
    current = clock.at(lot.release)
    cool = clock.duration(BAKE_COOLDOWN)
    forward = []
    loads = []
    for kind, recipe, amount, platforms in lot.route:
        duration = clock.duration(amount)
        if kind == 'qtime':
            forward.append((kind, recipe, duration, duration, {}, {}))
            current += duration
            if current > month:
                return None
            continue
        if kind == 'bake':
            resources = {'': ovens} if ovens else {}
        else:
            choices = available.get(recipe, {})
            resources = {group: choices[group] for group in platforms if group in choices}
        if not resources:
            return None
        occupied = duration + (cool if kind == 'bake' else 0)
        earliest = {group: min(gap(fixed[resource], max(current, 0), occupied, True)
                              for resource in ids)
                    for group, ids in resources.items()}
        current = min(earliest.values()) + duration
        if current > month:
            return None
        forward.append((kind, recipe, duration, occupied, resources, earliest))

    # Use a closed cutoff as a relaxation: production requires a strict
    # cutoff, but an event may occur between two of this model's coarse ticks.
    # Allow different machines in the two passes and ignore other production.
    latest = month
    for kind, recipe, duration, occupied, resources, earliest in reversed(forward):
        if kind == 'qtime':
            latest -= duration
            continue
        alternatives = []
        for group, ids in resources.items():
            last = max(_latest_fit(fixed[resource], latest + occupied - duration, occupied)
                       for resource in ids)
            if earliest[group] <= last:
                alternatives.append((group, _Load(occupied, earliest[group], last + occupied)))
        if not alternatives:
            return None
        latest = max(load.last_end - occupied for _, load in alternatives)
        loads.append((kind, recipe, alternatives))
    return loads


def _merged(blocks, clock):
    result = []
    for start, end in sorted((clock.at(start), clock.at(end)) for start, end in blocks):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def _capacity(resource_ids, fixed, mandatory, begin, end):
    free = 0
    for resource in resource_ids:
        blocked = sum(max(0, min(end, right) - max(begin, left)) for left, right in fixed[resource])
        extra = sum(load.in_window(begin, end) for load in mandatory[resource])
        # Required maintenance is disjoint from fixed reservations and other
        # required maintenance on this same resource in any valid schedule.
        free += max(0, end - begin - blocked - extra)
    return free


def _checkpoints(month, clock, lots, period_days):
    step = clock.duration(period_days * DAY)
    points = set(range(0, month, step)) | {month}
    releases = {clock.at(lot.release) for lot in lots}
    # Keep actual waves when there are few. Dense streams already use the
    # evenly spaced checkpoints and do not need a quadratic number of rows.
    if len(releases) <= 24:
        points.update(value for value in releases if 0 < value < month)
    return sorted(points)


def _add_energy_rows(model, terms, resource_ids, fixed, mandatory, windows, multiplier):
    from ortools.sat.python import cp_model

    active = 0
    for begin, end in windows:
        weighted = [(variable, load.in_window(begin, end)) for variable, load in terms]
        weighted = [(variable, need) for variable, need in weighted if need]
        capacity = multiplier * _capacity(resource_ids, fixed, mandatory, begin, end)
        if sum(need for _, need in weighted) <= capacity:
            continue
        variables, weights = zip(*weighted)
        # The row has integral LHS coefficients, so dividing their gcd and
        # rounding capacity down leaves precisely the same integer solutions.
        divisor = gcd(*weights)
        model.add(cp_model.LinearExpr.weighted_sum(variables, [weight // divisor for weight in weights])
                  <= capacity // divisor)
        active += 1
    return active


def _recipe_setup_rows(model, machines, cp_terms, recipe_terms, capacity, clock, plan_start):
    """Reserve inevitable recipe setup where the group lacks a free prior state."""
    from ortools.sat.python import cp_model

    carried = defaultdict(set)
    unknown = defaultdict(int)
    for machine in machines:
        group = machine['type']
        states = [machine.get('initialRecipe')]
        states.extend(wip.get('recipe') for wip in machine['wip']
                      if parse_date(wip['end']) >= plan_start)
        carried[group].update(recipe for recipe in states if recipe)
        unknown[group] += sum(not recipe for recipe in states)
    setup = clock.duration(REFERENCE_MINUTES * MIN)
    active = 0
    for group, terms in recipe_terms.items():
        new_recipes = [chosen for recipe, chosen in terms.items() if recipe not in carried[group]]
        maximum_new = len(new_recipes) - unknown[group]
        work = cp_terms[group]
        if maximum_new <= 0 or sum(load.duration for _, load in work) + maximum_new * setup <= capacity[group]:
            continue
        seen = []
        for chosen in new_recipes:
            used = model.new_bool_var('')
            model.add_max_equality(used, chosen)
            seen.append(used)
        introduced = model.new_int_var(0, maximum_new, '')
        model.add(introduced >= sum(seen) - unknown[group])
        # Every introduction beyond initial/WIP unknown states changes from
        # another known recipe. Its preparation consumes this group even if it
        # first ran on a lot outside the relaxation's selected set.
        work_terms = [variable for variable, _ in work] + [introduced]
        durations = [load.duration for _, load in work] + [setup]
        model.add(cp_model.LinearExpr.weighted_sum(work_terms, durations) <= capacity[group])
        active += 1
    return active


def primary_wafer_bound(data, *, wall_seconds=30, workers=1, verified_incumbent=None, period_days=7,
                        keep_accepted_borrows=False):
    """Bound only the first lexicographic component without using a schedule.

    An independently verified incumbent may be supplied to search directly for
    one more wafer. An infeasible threshold rules out all better full plans.
    """
    from ortools import __version__ as ortools_version
    from ortools.sat.python import cp_model

    if not isfinite(wall_seconds) or wall_seconds <= 0 or workers < 1 or type(period_days) is not int or period_days < 1:
        raise ValueError('Positive wall time, worker count and integer checkpoint days are required')
    if verified_incumbent is not None and (type(verified_incumbent) is not int or verified_incumbent < 0):
        raise ValueError('Verified incumbent wafers must be a nonnegative integer')
    started = monotonic()
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    stop = start + data['meta']['days'] * DAY
    lots = list(_lots(data))
    total = sum(lot.quantity for lot in lots)
    if verified_incumbent is not None and verified_incumbent > total:
        raise ValueError('Verified incumbent exceeds production lot demand')
    machines, chambers, static_blocks, mandatory_windows = _calendar(data, start, keep_accepted_borrows)
    instants = [start, stop, *(lot.release for lot in lots)]
    instants.extend(value for blocks in static_blocks.values() for block in blocks for value in block)
    instants.extend(value for windows in mandatory_windows.values() for _, first, last in windows for value in (first, last))
    durations = [DAY, HOUR, BAKE_COOLDOWN, *(duration for lot in lots for _, _, duration, _ in lot.route)]
    durations.extend(duration for windows in mandatory_windows.values() for duration, _, _ in windows)
    durations.extend(value * MIN for value in (data.get('cardSetupMinutes') or {}).values())
    durations.extend(row['hours'] * HOUR for row in data.get('borrow') or [])
    for row in data.get('borrow') or []:
        if row.get('start'):
            instants.append(parse_date(row['start']))
        elif row.get('date'):
            instants.append(local_day(parse_date(row['date'])))
    scope = ('completion-relaxation-retaining-accepted-borrows' if keep_accepted_borrows
             else 'global-completion-relaxation')
    common = dict(rawDemandUpperBound=total, verifiedIncumbent=verified_incumbent,
                  modelScope=scope, wallBudget=wall_seconds, workers=workers,
                  engine='OR-Tools CP-SAT ' + ortools_version, periodDays=period_days,
                  cutoffRelaxation='closed')
    try:
        clock = _Clock(start, instants, durations)
    except ValueError as exc:
        return dict(common, status='DEMAND_ONLY', upperBound=total, boundSource='rawDemand',
                    reason=str(exc), provenPrimary=(verified_incumbent == total),
                    totalSeconds=monotonic() - started)
    month = clock.at(stop)
    bake_horizon = month + clock.duration(BAKE_COOLDOWN)
    fixed = {key: _merged(value, clock) for key, value in static_blocks.items()}
    mandatory = defaultdict(tuple, {key: tuple(_Load(clock.duration(duration), clock.at(first), clock.at(last))
                                              for duration, first, last in value)
                                     for key, value in mandatory_windows.items()})
    cp_ids = defaultdict(list)
    for machine in machines:
        cp_ids[machine['type']].append(machine['id'])
    oven_ids = [chamber['id'] for chamber in chambers]
    available = _availability(data, machines)
    model = cp_model.CpModel()
    cp_terms, cp_recipes = defaultdict(list), defaultdict(lambda: defaultdict(list))
    bake_terms, bake_recipes = [], defaultdict(list)
    completed, quantities = [], []
    for lot in lots:
        loads = _optimistic_loads(lot, clock, month, available, oven_ids, fixed)
        if loads is None:
            continue
        selected = model.new_bool_var('')
        completed.append(selected)
        quantities.append(lot.quantity)
        for kind, recipe, alternatives in loads:
            if kind == 'bake':
                bake_terms.append((selected, alternatives[0][1]))
                bake_recipes[recipe].append(selected)
            elif len(alternatives) == 1:
                group, load = alternatives[0]
                cp_terms[group].append((selected, load))
                cp_recipes[group][recipe].append(selected)
            else:
                decisions = [model.new_bool_var('') for _ in alternatives]
                model.add(sum(decisions) == selected)
                for (group, load), decision in zip(alternatives, decisions):
                    cp_terms[group].append((decision, load))
                    cp_recipes[group][recipe].append(decision)

    route_upper = sum(quantities)
    if verified_incumbent is not None and verified_incumbent > route_upper:
        raise ValueError('Verified incumbent exceeds the independent route upper bound')
    checkpoints = _checkpoints(month, clock, lots, period_days)
    cp_windows = list(combinations(checkpoints, 2))
    cp_rows = sum(_add_energy_rows(model, terms, cp_ids[group], fixed, mandatory, cp_windows, 1)
                  for group, terms in cp_terms.items())
    cp_capacity = {group: _capacity(ids, fixed, mandatory, 0, month) for group, ids in cp_ids.items()}
    setup_rows = _recipe_setup_rows(model, machines, cp_terms, cp_recipes, cp_capacity, clock, start)
    bake_windows = list(combinations([*checkpoints, bake_horizon], 2))
    bake_rows = _add_energy_rows(model, bake_terms, oven_ids, fixed, mandatory, bake_windows, BAKE_BATCH_SIZE)
    if bake_recipes:
        batches = []
        for terms in bake_recipes.values():
            count = model.new_int_var(0, len(terms), '')
            model.add(sum(terms) <= BAKE_BATCH_SIZE * count)
            batches.append(count)
        capacity = _capacity(oven_ids, fixed, mandatory, 0, bake_horizon)
        width = clock.duration(28 * HOUR)
        model.add(sum(batches) <= capacity // width)
        bake_rows += 1

    objective = cp_model.LinearExpr.weighted_sum(completed, quantities)
    model.maximize(objective)
    threshold = verified_incumbent + 1 if verified_incumbent is not None else None
    if threshold is not None:
        model.add(objective >= threshold)
    modeling_seconds = monotonic() - started
    result = dict(common, routeUpperBound=route_upper, upperBound=route_upper, boundSource='route',
                  thresholdWafers=threshold, modelTimeQuantumUs=clock.quantum, monthTicks=month,
                  bakeHorizonTicks=bake_horizon, candidateLots=len(completed), activeCpWindows=cp_rows,
                  activeRecipeSetupRows=setup_rows,
                  activeBakeWindows=bake_rows, variableCount=len(model.proto.variables),
                  constraintCount=len(model.proto.constraints), modelSeconds=modeling_seconds)
    remaining = wall_seconds - modeling_seconds
    if threshold is not None and threshold > route_upper:
        result.update(status='ROUTE_THRESHOLD_INFEASIBLE', solveSeconds=0)
    elif remaining <= 0:
        result.update(status='BUILD_BUDGET_EXHAUSTED', solveSeconds=0)
    else:
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = workers
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.random_seed = 0
        solve_started = monotonic()
        status = solver.solve(model)
        result.update(status=solver.status_name(status), solveSeconds=monotonic() - solve_started,
                      solverWallSeconds=solver.wall_time, branches=solver.num_branches)
        if status == cp_model.INFEASIBLE and threshold is not None:
            result.update(upperBound=threshold - 1, boundSource='infeasibleRelaxationThreshold')
        elif status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            bound = solver.best_objective_bound
            achieved = solver.value(objective)
            if isfinite(bound) and achieved <= bound <= route_upper and route_upper <= 2**53:
                result.update(upperBound=ceil(bound), boundSource='solverRelaxation')
            result['relaxationPrimalWafers'] = achieved
    result['totalSeconds'] = monotonic() - started
    result['provenPrimary'] = verified_incumbent is not None and verified_incumbent == result['upperBound']
    return result
