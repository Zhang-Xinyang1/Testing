"""Full-delivery relaxation at the first-introduction changeover lower bound."""

from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations, pairwise
from math import ceil, comb, isfinite
from time import monotonic

from ortools import __version__ as ortools_version
from ortools.sat.python import cp_model

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import (_indices, _machine_masks, _machines, _processing_capacity,
                                    _recipe_occurrences, _required_work)
from input_rules import flow_product, resolve_wip, row_key
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import DAY, MIN, _parse_route, input_fingerprint, parse_date


@dataclass(frozen=True)
class _Block:
    active: object
    first: object
    last: object
    span: object
    prep: int


def _carried_recipes(machines, start, used):
    carried = defaultdict(int)
    initial_cards = {}
    for machine in _indices(used):
        observed = [row for row in machines[machine]['wip'] if parse_date(row['end']) >= start]
        if len(observed) != 1 or not observed[0].get('recipe') or parse_date(observed[0]['start']) >= start:
            raise ValueError('Recipe blocks require one known pre-month CP WIP event on every eligible machine')
        event = observed[0]
        carried[event['recipe']] |= 1 << machine
        if event.get('card') and not event.get('cardInferred'):
            initial_cards[machine] = event['card']
    return carried, initial_cards


def _card_costs(data, machines, known, quantum):
    """Minimum mounting time on first entry to a disjoint compatible card component."""
    dedicated = dedicated_card_types(data)
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    setup = {card: int(minutes * MIN // quantum) for card, minutes in (data.get('cardSetupMinutes') or {}).items()}
    if any(value < 0 for value in setup.values()):
        raise ValueError('Card setup durations must be nonnegative')
    default = int(REFERENCE_MINUTES * MIN) // quantum
    exclusive, shared = {}, defaultdict(list)
    for machine, initial in sorted(known.items()):
        equipment = machines[machine]
        cards_by_recipe = {
            row['recipe']: {card for card in row['cards']
                            if card_type_allows(dedicated, card, equipment['type'])}
            for row in data.get('recipes', ()) if (equipment['id'], row['recipe']) not in forbidden
        }
        remaining = {recipe for recipe, cards in cards_by_recipe.items() if cards}
        by_card = defaultdict(set)
        for recipe, compatible in cards_by_recipe.items():
            for card in compatible:
                by_card[card].add(recipe)
        while remaining:
            pending, recipes, cards = [min(remaining)], set(), set()
            while pending:
                recipe = pending.pop()
                if recipe not in remaining:
                    continue
                remaining.remove(recipe)
                recipes.add(recipe)
                for card in cards_by_recipe[recipe] - cards:
                    cards.add(card)
                    pending.extend(sorted(by_card[card] & remaining))
            if initial in cards:
                continue
            charge = min(setup.get(card, default) for card in cards)
            if charge == 0:
                continue
            if len(recipes) == 1:
                exclusive[machine, next(iter(recipes))] = charge
            else:
                shared[machine].append((tuple(sorted(recipes)), charge))
    return exclusive, shared


def _minimum_covers(jobs, free, existing, groups):
    lower = _recipe_occurrences(jobs, free, existing, groups)['additionalMachinesLowerBound']
    masks = {job.machines for job in jobs}
    eligible = 0
    for mask in masks:
        eligible |= mask
    added = tuple(_indices(eligible & ~existing))
    if lower > len(added) or comb(len(added), lower) > 20_000:
        raise ValueError('Recipe minimum-cover enumeration exceeds the supported size')
    demand = sum(job.duration for job in jobs)
    capacities = [_processing_capacity(jobs, free, m) for m in range(len(free))]
    covers = []
    for extra in combinations(added, lower):
        chosen = existing | sum(1 << machine for machine in extra)
        if (all(chosen & mask for mask in masks)
                and sum(capacities[machine] for machine in _indices(chosen)) >= demand):
            covers.append(chosen)
    return lower, covers


def _routes(data, work):
    # _required_work appends CP Work in source Lot and operation order for
    # each recipe. Attach its independently rounded windows to that route.
    by_recipe = {recipe: deque(items) for recipe, items in work.items()}
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    for index, row in enumerate(data.get('lots') or ()):
        if row_key(index) in excluded:
            continue
        flow = _parse_route(data, flow_product(row[0], row[1], flows))
        yield [(recipe, by_recipe[recipe].popleft()) for step, recipe, _ in flow if step.startswith('CP')]
    if any(by_recipe.values()):
        raise ValueError('Recipe block route and CP work indexes disagree')


def _new_block(model, active, available, horizon, prep, quantum):
    open_tick = available[0][0] // quantum
    close_tick = available[-1][1] // quantum
    first = model.new_int_var(open_tick, close_tick, 'recipe_first_processing')
    last = model.new_int_var(open_tick, close_tick, 'recipe_last_processing')
    span = model.new_int_var(prep, horizon, 'recipe_block_width')
    interval = model.new_optional_interval_var(first - prep, span, last, active, 'recipe_block')
    if prep:
        model.add(first >= open_tick + prep).only_enforce_if(active)
    return _Block(active, first, last, span, prep), interval


def _cover_partitions(options, lower):
    """Factor a complete set of singleton choices or bipartite pairs."""
    if lower not in (1, 2):
        return ()
    union = 0
    for mask in options:
        union |= mask
    if lower == 1:
        return (tuple(_indices(union)),)
    anchor = union & -union
    right = 0
    for mask in options:
        if mask & anchor:
            right |= mask ^ anchor
    left_machines = tuple(_indices(union & ~right))
    right_machines = tuple(_indices(right))
    expected = {(1 << a) | (1 << b) for a in left_machines for b in right_machines}
    return (left_machines, right_machines) if expected == set(options) else ()


def _recipe_blocks(model, covers, carried, target_counts, horizon, prep, free, quantum, exclusive_cards, exceptions):
    blocks, calendars, paid = {}, defaultdict(list), defaultdict(list)
    initial_blocks, other_blocks = {}, defaultdict(list)
    factored = 0
    for recipe, options in covers.items():
        machines = 0
        for mask in options:
            machines |= mask
        paid_recipe = {}
        for machine in _indices(machines):
            initial = bool(carried[recipe] & (1 << machine))
            if not free[machine]:
                continue  # A carried state may have no possible production.
            active = model.new_bool_var('recipe_block_used')
            if recipe in exceptions:
                model.add_implication(active, ~exceptions[recipe])
            head = 0 if initial else prep + exclusive_cards.get((machine, recipe), 0)
            block, interval = _new_block(model, active, free[machine], horizon, head, quantum)
            blocks[machine, recipe] = block
            calendars[machine].append(interval)
            if initial:
                initial_blocks[machine] = block
            else:
                paid[machine].append(head * active)
                paid_recipe[machine] = active
                other_blocks[machine].append(block)
        partitions = _cover_partitions([mask & ~carried[recipe] for mask in options], target_counts[recipe])
        if partitions:
            factored += 1
            for partition in partitions:
                model.add(sum(paid_recipe[machine] for machine in partition) == 1 - exceptions.get(recipe, 0))
        elif paid_recipe:
            active_flags = list(paid_recipe.values())
            allowed = [tuple(int(bool(mask & (1 << machine))) for machine in paid_recipe) for mask in options]
            if recipe in exceptions:
                active_flags.append(exceptions[recipe])
                allowed = [(*entry, 0) for entry in allowed] + [(0,) * len(paid_recipe) + (1,)]
            model.add_allowed_assignments(active_flags, allowed)
    for machine, first in initial_blocks.items():
        for block in other_blocks[machine]:
            # The known state can be used only before leaving it.
            model.add(first.last <= block.first - block.prep).only_enforce_if(first.active, block.active)
    for intervals in calendars.values():
        if len(intervals) > 1:
            model.add_no_overlap(intervals)
    capacities = {machine: sum(right - left for left, right in windows) // quantum
                  for machine, windows in enumerate(free)}
    return blocks, paid, capacities, factored


def _forced_blocks(covers, work):
    result = {}
    for recipe, jobs in work.items():
        for eligible in {job.machines for job in jobs}:
            candidates = {mask & eligible for mask in covers[recipe]}
            # These operations must all run in the same active block. The
            # identity of that machine may vary between minimum covers.
            if candidates and all(candidate.bit_count() == 1 for candidate in candidates):
                result[recipe, eligible] = sorted(candidate.bit_length() - 1 for candidate in candidates)
    return result


def recipe_block_threshold(data, *, wall_seconds=45, quantum_ms=60_000, through=None, progress=None):
    """Try to rule out an introduction budget with optional recipe exceptions.

    Returns a bound on the full domain conditional on all scorable wafers
    completing in month. Only an INFEASIBLE relaxation can improve the bound.
    """
    if not isfinite(wall_seconds) or wall_seconds <= 0 or type(quantum_ms) is not int or quantum_ms <= 0:
        raise ValueError('Recipe-block wall budget and time quantum must be positive')
    if through is not None and (type(through) is not int or through < 0):
        raise ValueError('Recipe-block threshold must be a nonnegative integer')
    started = monotonic()
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    horizon_ms = ceil(data['meta']['days'] * DAY)
    machines, free = _machines(data, start, horizon_ms)
    groups, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon_ms, free, groups, eligibility)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    carried, known_cards = _carried_recipes(machines, start, used)
    results = {recipe: _minimum_covers(jobs, free, carried[recipe], groups.values())
               for recipe, jobs in sorted(work.items())}
    counts = {recipe: row[0] for recipe, row in results.items()}
    covers = {recipe: row[1] for recipe, row in results.items()}
    base = sum(counts.values())
    threshold = base if through is None else through
    outcome = dict(scope='complete-production-domain-at-full-monthly-delivery', requiredMonthlyWafers=wafers,
                   inputSha256=input_fingerprint(data), threshold=threshold, quantumMs=quantum_ms,
                   initialChangeoverLowerBound=base, monthlyChangeoversLowerBound=base,
                   testedMinimumCovers=sum(map(len, covers.values())), engine='OR-Tools CP-SAT ' + ortools_version)
    if threshold < base:
        return dict(outcome, status='BELOW_INTRODUCTION_BOUND', wallSeconds=monotonic()-started)
    max_exceptions = threshold - base
    missing = [recipe for recipe, options in covers.items() if not options]
    if max_exceptions < len(missing):
        return dict(outcome, status='NO_MINIMUM_COVER', monthlyChangeoversLowerBound=base + len(missing),
                    wallSeconds=monotonic()-started)

    model = cp_model.CpModel()
    # Every recipe that consumes more counted changes than its certified
    # introduction minimum costs at least one unit of the excess budget.
    # Discard all its physical blocks, while retaining the route timings.
    exceptions = {recipe: model.new_bool_var('allow_extra_recipe_change') for recipe in covers} if max_exceptions else {}
    if exceptions:
        model.add(sum(exceptions.values()) <= max_exceptions)
        for recipe in missing:
            model.add(exceptions[recipe] == 1)
    horizon = ceil(horizon_ms / quantum_ms)
    prep = int(REFERENCE_MINUTES * MIN) // quantum_ms
    exclusive_cards, shared_cards = _card_costs(data, machines, known_cards, quantum_ms)
    blocks, paid, capacities, factored = _recipe_blocks(model, covers, carried, counts, horizon, prep, free, quantum_ms,
                                                       exclusive_cards, exceptions)
    forced = _forced_blocks(covers, work)
    assigned_groups, machine_work = defaultdict(list), defaultdict(list)
    route_orders = set()
    routed = projected = 0
    for route in _routes(data, work):
        starts = []
        forced_route = []
        for recipe, job in route:
            duration = job.duration // quantum_ms
            lower, upper = job.release // quantum_ms, (job.deadline - job.duration) // quantum_ms
            begin = model.new_int_var(lower, upper, 'cp_processing_start')
            starts.append((begin, job.release))
            routed += 1
            key = recipe, job.machines
            if key in forced:
                assigned_groups[key].append((begin, duration))
                forced_route.append(key)
                projected += 1
        for (prior, earliest), (current, next_earliest) in pairwise(starts):
            model.add(current >= prior + (next_earliest - earliest) // quantum_ms)
        for prior, current in combinations(forced_route, 2):
            if prior[0] != current[0]:
                for machine in set(forced[prior]).intersection(forced[current]):
                    route_orders.add((machine, prior[0], current[0]))

    # When two groups with a known route order choose the same machine, the
    # projection's two distinct blocks have that whole-block order as well.
    for machine, earlier, later in sorted(route_orders):
        before, after = blocks[machine, earlier], blocks[machine, later]
        model.add(before.last <= after.first - after.prep).only_enforce_if(before.active, after.active)

    for (recipe, eligible), members in assigned_groups.items():
        machines_for_group = forced[recipe, eligible]
        choices = [blocks[machine, recipe] for machine in machines_for_group]
        exception = exceptions.get(recipe)
        model.add(sum(block.active for block in choices) == 1 - (exception if exception is not None else 0))
        load = sum(duration for _, duration in members)
        intervals = []
        for begin, duration in members:
            if duration and exception is None:
                intervals.append(model.new_fixed_size_interval_var(begin, duration, 'projected_processing'))
            elif duration:
                intervals.append(model.new_optional_fixed_size_interval_var(begin, duration, ~exception,
                                                                            'projected_processing'))
        if len(intervals) > 1:
            model.add_no_overlap(intervals)
        first = model.new_int_var(0, horizon, 'required_group_first')
        last = model.new_int_var(0, horizon, 'required_group_last')
        for begin, duration in members:
            model.add(begin >= first)
            model.add(begin + duration <= last)
        for machine, block in zip(machines_for_group, choices):
            model.add(first >= block.first).only_enforce_if(block.active)
            model.add(last <= block.last).only_enforce_if(block.active)
            machine_work[machine, recipe].append(load * block.active)
    by_machine = defaultdict(list)
    for (machine, recipe), terms in machine_work.items():
        block = blocks[machine, recipe]
        model.add(sum(terms) + block.prep * block.active <= block.span)
        by_machine[machine].extend(terms)
    shared_rows = 0
    for machine in sorted(paid.keys() | by_machine.keys() | shared_cards.keys()):
        shared_load = []
        for recipes, charge in shared_cards[machine]:
            choices = [blocks[machine, recipe].active for recipe in recipes if (machine, recipe) in blocks]
            if choices:
                visit = model.new_bool_var('card_component_used')
                model.add_max_equality(visit, choices)
                shared_load.append(charge * visit)
                shared_rows += 1
        model.add(sum(by_machine[machine]) + sum(paid[machine]) + sum(shared_load) <= capacities[machine])

    outcome.update(variableCount=len(model.proto.variables), constraintCount=len(model.proto.constraints),
                   blocks=len(blocks), routedCpOperations=routed, projectedCpOperations=projected,
                   blockPrecedenceRows=len(route_orders), factoredRecipeCovers=factored,
                   exclusiveCardEntryBlocks=sum(block.prep > prep for block in blocks.values()),
                   sharedCardComponentRows=shared_rows,
                   allowedRecipeExceptions=max_exceptions,
                   modelProtoSha256=sha256(model.proto.SerializeToString(deterministic=True)).hexdigest(),
                   modelSeconds=monotonic()-started)
    if progress:
        progress(outcome | {'event': 'model'})
    remaining = wall_seconds - (monotonic()-started)
    if remaining <= 0:
        return dict(outcome, status='BUILD_BUDGET_EXHAUSTED', wallSeconds=monotonic()-started)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = remaining
    status = solver.solve(model)
    outcome.update(status=solver.status_name(status), branches=solver.num_branches,
                   solverWallSeconds=solver.wall_time, wallSeconds=monotonic()-started)
    if status == cp_model.INFEASIBLE:
        outcome['monthlyChangeoversLowerBound'] = threshold + 1
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        outcome['relaxationBlocks'] = [dict(machine=machine, recipe=recipe, first=solver.value(block.first),
                                           last=solver.value(block.last))
                                       for (machine, recipe), block in blocks.items() if solver.value(block.active)]
        outcome['relaxedRecipes'] = [recipe for recipe, allowed in exceptions.items() if solver.value(allowed)]
    return outcome
