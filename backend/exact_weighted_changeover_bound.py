"""Replayable full-delivery lower bounds via weighted CP type capacities."""

from collections import defaultdict
from itertools import product
from math import ceil, floor, isfinite, prod

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import (_free_spans, _indices, _machine_masks, _machines,
                                    _processing_capacity, _required_work)
from input_rules import resolve_wip
from platforms import clean_type, normalize_platforms
from scheduler import DAY, HOUR, MIN, calendar_snapshot, input_fingerprint, parse_date


METHOD = 'weighted-cp-type-capacity'
SCOPE = 'complete-production-domain-at-full-monthly-delivery'


def _capacities(data, start, end, conservative):
    from exact_upper_bound import _calendar

    nominal, issues = calendar_snapshot(data)
    if issues or any(row['status'] != 'on-time' for row in nominal):
        raise ValueError('A weighted production certificate requires every source borrowing to be accepted')
    machines, _, fixed, mandatory = _calendar(data, start, keep_accepted_borrows=True)
    horizon = ceil(end - start)
    capacities = defaultdict(int)
    device_capacities = {}
    for machine in machines:
        key = machine['id']
        free = sum(right - left for left, right in _free_spans(fixed[key], start, horizon))
        occupied = sum(max(0, floor(duration) - ceil(max(0, start - left)) - ceil(max(0, right - end)))
                       for duration, left, right in mandatory[key] if not conservative or left < end - DAY)
        device_capacities[key] = max(0, free - occupied)
        capacities[machine['type']] += device_capacities[key]
    if conservative:
        # Dropping any last-day obligation and rounding each type's free
        # capacity upward both enlarge the original production domain.
        hour = int(HOUR)
        capacities = {group: -(-value // hour) * hour for group, value in capacities.items()}
    return dict(capacities), device_capacities


def _type_mask(machine_mask, groups):
    return sum(1 << i for i, machines in enumerate(groups) if machine_mask & machines)


def _carry(machines, start, used, group_ids):
    recipes = defaultdict(int)
    recipe_machines = defaultdict(int)
    initial_cards = defaultdict(set)
    unknown_cards = 0
    for machine in _indices(used):
        row = machines[machine]
        observations = [event for event in row['wip'] if parse_date(event['end']) >= start]
        if len(observations) != 1 or not observations[0].get('recipe') or parse_date(observations[0]['start']) >= start:
            raise ValueError('The weighted certificate requires one known pre-month CP WIP recipe on every eligible machine')
        event, group = observations[0], group_ids[row['type']]
        recipes[event['recipe']] |= 1 << group
        recipe_machines[event['recipe']] |= 1 << machine
        if event.get('cardInferred') or not event.get('card'):
            unknown_cards |= 1 << group
        else:
            initial_cards[group].add(event['card'])
    return recipes, recipe_machines, initial_cards, unknown_cards


def _components(cards_by_recipe, recipes, card_prep):
    if not card_prep:
        return tuple(((recipe,), set()) for recipe in sorted(recipes))
    by_card = defaultdict(set)
    for recipe, cards in cards_by_recipe.items():
        for card in cards:
            by_card[card].add(recipe)
    remaining = set(cards_by_recipe)
    components = []
    while remaining:
        pending, members, cards = [min(remaining)], set(), set()
        while pending:
            recipe = pending.pop()
            if recipe not in remaining:
                continue
            remaining.remove(recipe)
            members.add(recipe)
            for card in cards_by_recipe[recipe] - cards:
                cards.add(card)
                pending.extend(sorted(by_card[card] & remaining))
        if active := sorted(members & recipes):
            components.append((tuple(active), cards))
    return components


def _recipe_options(jobs, carried, region_masks, type_weights, recipe_setup):
    choices = 0
    for eligible in jobs:
        choices |= eligible
    options = []
    selected = choices
    while selected:
        if all(selected & eligible for eligible in jobs):
            introductions = selected & ~carried
            forced = sum(weight * amount for region, weight in region_masks for eligible, amount in jobs.items()
                         if not (selected & eligible & ~region))
            prep = recipe_setup * sum(type_weights[group] for group in _indices(introductions))
            options.append((introductions.bit_count(), selected, forced + prep))
        selected = (selected - 1) & choices
    return options


def _work_upper_in_region(recipients, touching, capacity_by_mask):
    """Take the minimum of integer cuts bounding flow into the recipient types."""
    candidate = recipients
    limit = capacity_by_mask[recipients]
    while candidate:
        limit = min(limit, capacity_by_mask[recipients ^ candidate] + touching[candidate])
        candidate = (candidate - 1) & recipients
    return limit


def _machine_options(work, jobs, carried, type_machines, machine_capacities, free,
                     type_weights, recipe_setup, max_count):
    eligible = 0
    for job in work:
        eligible |= job.machines
    groups = []
    for machine_mask in type_machines:
        candidates = machine_mask & eligible
        limits = {m: _processing_capacity(work, free, m) for m in _indices(candidates)}
        old = candidates & carried
        headroom = sum(min(limits[m], machine_capacities[m]) for m in _indices(old))
        extra = sorted((min(limits[m], max(0, machine_capacities[m] - recipe_setup))
                        for m in _indices(candidates & ~carried)), reverse=True)
        choices = [(False, 0, 0)]
        if old:
            choices.append((True, 0, headroom))
        for count, additionally in enumerate(extra[:max_count], 1):
            headroom += additionally
            choices.append((True, count, headroom))
        groups.append(choices)
    if prod(map(len, groups)) > 900_000:
        raise ValueError('Per-machine occupancy combinations exceed the exact replay budget')

    type_count = len(type_machines)
    universe = (1 << type_count) - 1
    touching = [sum(duration for mask, duration in jobs.items() if mask & region) for region in range(universe + 1)]
    total = touching[universe]
    ascending = sorted(range(type_count), key=type_weights.__getitem__)
    first_cost = type_weights[ascending[0]] * total
    prefix, previous, tiers = 0, type_weights[ascending[0]], []
    for group in ascending:
        weight = type_weights[group]
        if weight > previous:
            tiers.append((prefix, weight - previous))
        prefix |= 1 << group
        previous = weight

    best = {}
    for chosen in product(*groups):
        count = sum(number for _, number, _ in chosen)
        if count > max_count:
            continue
        selected = sum(1 << index for index, (active, _, _) in enumerate(chosen) if active)
        if not all(mask & selected for mask in jobs):
            continue
        capacities = [limit for _, _, limit in chosen]
        by_mask = [sum(capacities[index] for index in _indices(mask)) for mask in range(universe + 1)]
        if _work_upper_in_region(universe, touching, by_mask) < total:
            continue
        work_cost = first_cost + sum(increment * (total - _work_upper_in_region(region, touching, by_mask))
                                     for region, increment in tiers)
        prep = recipe_setup * sum(number * type_weights[index] for index, (_, number, _) in enumerate(chosen))
        _minimum(best, (count, selected), work_cost + prep)
    return [(count, selected, cost) for (count, selected), cost in sorted(best.items())]


def _minimum(target, key, cost):
    if key not in target or cost < target[key]:
        target[key] = cost


def weighted_changeover_certificate(data, regions, *, through, recipe_prep=True, card_prep=False,
                                    conservative=False, machine_capacity=False):
    """Return a solver-free integer certificate under complete monthly delivery.

    A true schedule induces selected type sets for each recipe. Each type
    lacking carry-in must be introduced with at least one counted change.
    Capacity admits all permitted appointment times and all eligible resources.
    Rows may overlap. All loads and their capacities are multiplied by the
    same positive integer weights before projection.
    """
    if type(through) is not int or through < 0 or not regions:
        raise ValueError('A positive weighted region and a nonnegative introduction budget are required')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    stop = start + data['meta']['days'] * DAY
    horizon = ceil(stop - start)
    machines, free = _machines(data, start, horizon)
    groups, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon, free, groups, eligibility)
    names = tuple(sorted(groups))
    if len(names) > 8:
        raise ValueError('A weighted certificate supports up to eight CP types')
    group_ids = {name: index for index, name in enumerate(names)}
    type_machines = tuple(groups[name] for name in names)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    carried, recipe_machines, initial_cards, unknown_cards = _carry(machines, start, used, group_ids)
    capacities, devices = _capacities(data, start, stop, conservative)
    machine_capacities = [devices.get(machine['id'], 0) for machine in machines]
    normalized, region_masks = [], []
    for groups_in_region, weight in regions:
        selected = sorted({clean_type(name) for name in groups_in_region})
        if type(weight) is not int or weight <= 0 or not selected or set(selected) - group_ids.keys():
            raise ValueError('Each weighted capacity row requires known CP types and a positive integer weight')
        normalized.append({'types': selected, 'weight': weight})
        region_masks.append((sum(1 << group_ids[name] for name in selected), weight))
    type_weights = [sum(weight for mask, weight in region_masks if mask & (1 << i)) for i in range(len(names))]
    right_side = sum(weight * capacities.get(name, 0) for name, weight in zip(names, type_weights))
    options = {}
    recipe_setup = floor(REFERENCE_MINUTES * MIN) if recipe_prep else 0
    for recipe, jobs in sorted(work.items()):
        job_types = defaultdict(int)
        for job in jobs:
            job_types[_type_mask(job.machines, type_machines)] += job.duration
        options[recipe] = (_machine_options(jobs, job_types, recipe_machines[recipe], type_machines,
                                           machine_capacities, free, type_weights, recipe_setup, through)
                           if machine_capacity else
                           _recipe_options(job_types, carried[recipe], region_masks, type_weights, recipe_setup))

    cards_by_recipe = {row['recipe']: set(row['cards']) for row in data.get('recipes', ())}
    card_minutes = data.get('cardSetupMinutes') or {}
    if any(not isfinite(value) or value < 0 for value in card_minutes.values()):
        raise ValueError('Card mounting duration must be finite and nonnegative')
    components, total = [], {0: 0}
    for recipes, cards in _components(cards_by_recipe, set(work), card_prep):
        terms = {(0, 0): 0}
        for recipe in recipes:
            following = {}
            for (prior, visited), value in terms.items():
                for count, selected, load in options[recipe]:
                    if prior + count <= through:
                        _minimum(following, (prior + count, visited | selected), value + load)
            terms = following
        free_card_types = unknown_cards | sum(1 << group for group, fitted in initial_cards.items() if fitted & cards)
        minimum_mount = min((floor(card_minutes.get(card, REFERENCE_MINUTES) * MIN) for card in cards), default=0)
        best = {}
        for (count, visited), cost in terms.items():
            mounting = minimum_mount * sum(type_weights[group] for group in _indices(visited & ~free_card_types))
            _minimum(best, count, cost + mounting)
        combined = {}
        for earlier, cost in total.items():
            for later, component in best.items():
                if earlier + later <= through:
                    _minimum(combined, earlier + later, cost + component)
        total = combined
        components.append({'recipeCount': len(recipes), 'cardCount': len(cards), 'minimumMountMs': minimum_mount,
                           'minimumByExactIntroductions': [best.get(k) for k in range(through + 1)]})
    comparisons = []
    least = None
    for budget in range(through + 1):
        if budget in total:
            least = total[budget] if least is None else min(least, total[budget])
        comparisons.append({'budget': budget, 'minimumWeightedMs': least,
                            'excessWeightedMs': least - right_side if least is not None else None,
                            'excluded': least is None or least > right_side})
    bound = max((row['budget'] + 1 for row in comparisons if row['excluded']), default=0)
    result = dict(method=METHOD, scope=SCOPE, inputSha256=input_fingerprint(data), requiredMonthlyWafers=wafers,
                monthlyChangeoversLowerBound=bound, wholeChangeoversLowerBound=bound,
                through=through, recipePrep=recipe_prep, cardPrep=card_prep, conservativeCalendar=conservative,
                regions=normalized,
                typeCapacityUpperMs=capacities, weightedCapacityUpperMs=right_side,
                budgetComparisons=comparisons, cardComponents=components)
    if machine_capacity:
        result['machineCapacity'] = True
    return result
