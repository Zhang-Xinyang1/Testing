"""Integer two-region CP type-cover relaxation and fixed-mask replays."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import replace
from itertools import product
from math import ceil, floor, isfinite, prod

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _indices, _machine_masks, _machines, _recipe_occurrences, _required_work
from exact_weighted_changeover_bound import _carry, _components, _type_mask
from input_rules import resolve_wip
from platforms import card_type_allows, clean_type, dedicated_card_types, normalize_platforms
from scheduler import DAY, MIN, input_fingerprint, parse_date


METHOD = 'two-region-pareto-cp-type-cover'


class _LimitExceeded(Exception):
    pass


def _card_groups(data, machines, group_names, group_masks, work, initial_cards, unknown, enabled):
    if not enabled:
        return (), {}
    restricted = dedicated_card_types(data)
    forbidden = {(rule['eqp'], rule['recipe']) for rule in data.get('constraints') or ()}
    durations = data.get('cardSetupMinutes') or {}
    if any(not isfinite(value) or value < 0 for value in durations.values()):
        raise ValueError('Card mounting duration must be finite and nonnegative')
    groups, membership = [], defaultdict(int)
    for index, (name, mask) in enumerate(zip(group_names, group_masks)):
        if unknown & (1 << index):
            continue
        enabled_ids = {machines[m]['id'] for m in _indices(mask) if machines[m]['available']}
        cards_by_recipe = {
            row['recipe']: {card for card in row['cards'] if card_type_allows(restricted, card, name)}
            for row in data.get('recipes', ())
            if any((machine, row['recipe']) not in forbidden for machine in enabled_ids)
        }
        for recipes, cards in _components(cards_by_recipe, set(work), True):
            if not cards or cards & initial_cards[index]:
                continue
            cost = min(floor(durations.get(card, REFERENCE_MINUTES) * MIN) for card in cards)
            if cost:
                for recipe in recipes:
                    membership[recipe, index] |= 1 << len(groups)
                groups.append((index, cost, recipes))
    return tuple(groups), membership


def _recipe_menus(work, group_masks, region_masks, free, carried_types, carried_machines, setup, membership):
    minimum, menus, considered = 0, {}, {}
    for recipe, jobs in sorted(work.items()):
        carry = carried_machines[recipe]
        base = _recipe_occurrences(jobs, free, carry, group_masks)['additionalMachinesLowerBound']
        minimum += base
        typed_jobs = [(job, _type_mask(job.machines, group_masks)) for job in jobs]
        capable = 0
        for _, job_mask in typed_jobs:
            capable |= job_mask
        considered[recipe], menus[recipe] = [], []
        for used in range(1, 1 << len(group_masks)):
            if used & ~capable or any(not (job_types & used) for _, job_types in typed_jobs):
                continue
            considered[recipe].append(used)
            eligible = sum(group_masks[index] for index in _indices(used))
            narrowed = [replace(job, machines=job.machines & eligible) for job, _ in typed_jobs]
            # This optional per-mask check uses the same optimistic cover capacity relaxation.
            try:
                local = _recipe_occurrences(narrowed, free, carry & eligible,
                                            group_masks)['additionalMachinesLowerBound']
            except ValueError as error:
                if str(error) != 'Full delivery exceeds optimistic CP recipe processing capacity':
                    raise
                continue
            new = used & ~carried_types[recipe]
            extra = max(base, local, new.bit_count()) - base
            a, ac = (sum(job.duration for job, job_types in typed_jobs if not (job_types & used & ~area))
                     + setup * (new & area).bit_count() for area in region_masks)
            cards = 0
            for index in _indices(used):
                cards |= membership.get((recipe, index), 0)
            menus[recipe].append((used, extra, a, ac, cards, new.bit_count()))
    return minimum, menus, considered


def _component_variants(menus, cards, region_masks, capacity, remaining, limit, pure_type=False):
    # A card component cannot span two convolution units. Connect its recipes first.
    links = defaultdict(set)
    for _, _, recipes in cards:
        for recipe in recipes:
            links[recipe].update(recipes)
    pending, units = set(menus), []
    while pending:
        todo, members = [min(pending)], []
        while todo:
            recipe = todo.pop()
            if recipe in pending:
                pending.remove(recipe)
                members.append(recipe)
                todo.extend(sorted(links[recipe] & pending))
        recipes = tuple(sorted(members))
        pools = [menus[recipe] for recipe in recipes]
        if prod(map(len, pools)) > limit:
            raise _LimitExceeded('card component combinations')
        entries = []
        for picks in product(*pools):
            type_count = sum(pick[5] for pick in picks)
            extra = type_count if pure_type else sum(pick[1] for pick in picks)
            if extra > remaining:
                continue
            mounting = 0
            for pick in picks:
                mounting |= pick[4]
            charges = [sum(cards[bit][1] for bit in _indices(mounting) if area & (1 << cards[bit][0]))
                       for area in region_masks]
            a = sum(pick[2] for pick in picks) + charges[0]
            ac = sum(pick[3] for pick in picks) + charges[1]
            if a <= capacity[0] and ac <= capacity[1]:
                entries.append((extra, a, ac, tuple(pick[0] for pick in picks), type_count))
        units.append((recipes, entries))
    return units


def _combine(left, right, budget, capacity, limit):
    exact = [{} for _ in range(budget + 1)]
    entries = 0
    for used, a, ac, witness in left:
        for extra, da, dac, extra_witness in right:
            count, x, y = used + extra, a + da, ac + dac
            if count > budget or x > capacity[0] or y > capacity[1]:
                continue
            row = exact[count]
            candidate = (y, witness | extra_witness)
            if x not in row:
                entries += 1
                if entries > limit:
                    raise _LimitExceeded('unpruned convolution states')
                row[x] = candidate
            elif candidate < row[x]:
                row[x] = candidate
    best = [capacity[1] + 1] * len(exact)
    keep = []
    for x, count, y, witness in sorted((x, count, y, witness) for count, row in enumerate(exact)
                                       for x, (y, witness) in row.items()):
        if min(best[:count+1]) > y:
            best[count] = y
            keep.append((count, x, y, witness))
    return tuple(keep)


def _check_atoms(units, variants, left, right, budget, capacity, limit):
    supported = defaultdict(set)
    for i, (recipes, entries) in enumerate(units):
        complement = _combine(left[i], right[i+1], budget, capacity, limit)
        queries = []
        for remaining in range(budget + 1):
            available = sorted((a, ac) for used, a, ac, _ in complement if used <= remaining)
            xs, best = [], []
            least_ac = capacity[1] + 1
            for a, ac in available:
                xs.append(a)
                least_ac = min(least_ac, ac)
                best.append(least_ac)
            queries.append((xs, best))
        for (extra, a, ac, _), (_, _, _, masks, _) in zip(variants[i], entries):
            xs, best = queries[budget-extra]
            j = bisect_right(xs, capacity[0]-a) - 1
            if j >= 0 and ac + best[j] <= capacity[1]:
                for recipe, mask in zip(recipes, masks):
                    supported[recipe].add(mask)
    return supported


def _verify_pure_type_saturation(menus, mounts, region_masks, capacity, through, state_limit):
    if through == 0:
        return True
    maximum = through - 1
    active = ((0, 0, 0, 0),)
    for _, entries in _component_variants(menus, mounts, region_masks, capacity, maximum, state_limit, pure_type=True):
        terms = tuple((used, a, ac, 0) for used, a, ac, _, _ in entries)
        active = _combine(active, terms, maximum, capacity, state_limit)
        if not active:
            return True
    return False


def _joint_profiles(units, suffix, supported, budget, capacity, joint_limit, state_limit, exact_types):
    """Enumerate actual local tuples, using suffix dominance only to test possible completion."""
    components = []
    for recipes, entries in units:
        choices = [entry for entry in entries if all(mask in supported[recipe]
                                                     for recipe, mask in zip(recipes, entry[3]))]
        components.append(choices)
    order = sorted(supported)
    columns = {recipe: i for i, recipe in enumerate(order)}
    positions = [tuple(columns[recipe] for recipe in recipes) for recipes, _ in units]
    selected = [0] * len(order)
    profiles = []
    visited = 0
    maximum_visits = max(state_limit * 4, joint_limit * 128)

    def visit(index, used, a, ac, pure_types):
        nonlocal visited
        visited += 1
        if visited > maximum_visits:
            raise _LimitExceeded('joint type profile search nodes')
        if exact_types is not None and pure_types > exact_types:
            return
        if not any(used + remaining <= budget and a + lower_a <= capacity[0] and ac + lower_ac <= capacity[1]
                   for remaining, lower_a, lower_ac, _ in suffix[index]):
            return
        if index == len(components):
            if exact_types is None or pure_types == exact_types:
                if len(profiles) >= joint_limit:
                    raise _LimitExceeded('joint type profile result rows')
                profiles.append(tuple(selected))
            return
        for count, lower_a, lower_ac, masks, new_types in components[index]:
            for position, mask in zip(positions[index], masks):
                selected[position] = mask
            visit(index+1, used+count, a+lower_a, ac+lower_ac, pure_types+new_types)

    visit(0, 0, 0, 0, 0)
    return dict(jointStatus='COMPLETE', jointRecipeOrder=order, jointTypeMasks=[list(row) for row in sorted(profiles)],
                jointProfileCount=len(profiles), jointVisitedNodes=visited)


def pareto_type_cover(data, regions, *, through, type_capacity_upper_ms=None, recipe_prep=True,
                      card_prep=True, state_limit=16_384, joint_limit=None, exact_type_introductions=None):
    """Return the type masks surviving the two capacity rows at the given budget.

    A caller-supplied capacity is an assumption of this replay. By default,
    only provably fixed resource reservations are deducted. Supported masks
    preserve candidates for a full model. A representative of a Pareto state
    is never used to exclude another physical schedule with the same mask.
    Request a joint enumeration to retain every compatible tuple of masks.
    An exact type-introduction count is applied only after proving saturation
    with the type count itself, independent of minimum machine touches.
    """
    if type(through) is not int or through < 0 or type(state_limit) is not int or state_limit < 1:
        raise ValueError('Nonnegative introduction threshold and positive state limit required')
    if joint_limit is not None and (type(joint_limit) is not int or joint_limit < 1):
        raise ValueError('A joint enumeration requires a positive row limit')
    if exact_type_introductions is not None and (type(exact_type_introductions) is not int
            or exact_type_introductions != through or joint_limit is None):
        raise ValueError('An exact pure type count requires joint enumeration and the same threshold')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    horizon = ceil(data['meta']['days'] * DAY)
    machines, free = _machines(data, start, horizon)
    groups, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon, free, groups, eligibility)
    names = tuple(sorted(groups))
    if len(names) > 8:
        raise ValueError('At most eight CP types are supported by the exact type enumeration')
    ids = {name: i for i, name in enumerate(names)}
    group_masks = tuple(groups[name] for name in names)
    normalized = tuple(tuple(sorted({clean_type(name) for name in region})) for region in regions)
    if len(normalized) != 2 or any(not region or set(region) - ids.keys() for region in normalized):
        raise ValueError('Two nonempty regions of known CP types are required')
    region_masks = tuple(sum(1 << ids[name] for name in region) for region in normalized)
    supplied = type_capacity_upper_ms is not None
    if supplied:
        capacities = {clean_type(name): value for name, value in type_capacity_upper_ms.items()}
        if capacities.keys() != ids.keys() or any(type(ms) is not int or ms < 0 for ms in capacities.values()):
            raise ValueError('Supply a nonnegative integer millisecond upper bound for each known CP type')
    else:
        capacities = {name: sum(end-begin for i in _indices(groups[name]) for begin,end in free[i]) for name in names}
    capacity = tuple(sum(capacities[name] for name in region) for region in normalized)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    carried, physical_carry, cards, unknown = _carry(machines, start, used, ids)
    mounts, membership = _card_groups(data, machines, names, group_masks, work, cards, unknown, card_prep)
    setup = floor(REFERENCE_MINUTES * MIN) if recipe_prep else 0
    base, menus, considered = _recipe_menus(work, group_masks, region_masks, free, carried, physical_carry,
                                            setup, membership)
    result = dict(method=METHOD, inputSha256=input_fingerprint(data), requiredMonthlyWafers=wafers,
                  typeOrder=list(names), regions=[list(region) for region in normalized], through=through,
                  recipePrep=recipe_prep, cardPrep=card_prep, stateLimit=state_limit,
                  capacitySource='caller-supplied-upper-bounds' if supplied else 'fixed-reservations-only',
                  typeCapacityUpperMs=capacities, regionCapacityUpperMs=list(capacity), baseIntroductions=base)
    budget = through - base
    supported, witnessed = {}, []
    prefix_sizes, suffix_sizes = [], []
    if joint_limit is not None:
        result.update(jointLimit=joint_limit, exactTypeIntroductions=exact_type_introductions, jointTypeMasks=None)
    if budget >= 0:
        try:
            units = _component_variants(menus, mounts, region_masks, capacity, budget, state_limit)
            width = max((len(entries).bit_length() for _, entries in units), default=1)
            variants = [tuple((extra, a, ac, (j+1) << (i*width)) for j, (extra, a, ac, _, _) in enumerate(entries))
                        for i, (_, entries) in enumerate(units)]
            zero = ((0, 0, 0, 0),)
            left, right = [zero], [zero] * (len(units)+1)
            for group in variants:
                left.append(_combine(left[-1], group, budget, capacity, state_limit))
                if sum(map(len, left)) > state_limit * 4:
                    raise _LimitExceeded('retained prefix states')
            if left[-1]:
                for i in reversed(range(len(units))):
                    right[i] = _combine(variants[i], right[i+1], budget, capacity, state_limit)
                    if sum(map(len, right)) > state_limit * 4:
                        raise _LimitExceeded('retained suffix states')
                supported = _check_atoms(units, variants, left, right, budget, capacity, state_limit)
                choice_mask = (1 << width) - 1
                for extra,a,ac,witness in left[-1]:
                    picked = {}
                    for i, (recipes, entries) in enumerate(units):
                        choice = ((witness >> (i*width)) & choice_mask)-1
                        picked.update(zip(recipes, entries[choice][3]))
                    witnessed.append(dict(introductions=base+extra, regionLoadMs=[a, ac], typeMasks=dict(sorted(picked.items()))))
            prefix_sizes, suffix_sizes = list(map(len, left)), list(map(len, right))
        except _LimitExceeded as error:
            return result | dict(status='INCOMPLETE', reason=str(error), supportedTypeMasks=None)
    kept = {recipe: sorted(supported.get(recipe, ())) for recipe in considered}
    removed = {recipe: sorted(set(considered[recipe]) - set(masks)) for recipe,masks in kept.items()}
    if joint_limit is not None:
        try:
            if not witnessed:
                result.update(jointStatus='COMPLETE', jointRecipeOrder=sorted(kept), jointTypeMasks=[],
                              jointProfileCount=0, jointVisitedNodes=0)
            elif exact_type_introductions is not None and not _verify_pure_type_saturation(
                    menus, mounts, region_masks, capacity, exact_type_introductions, state_limit):
                result.update(jointStatus='UNPROVED_TYPE_SATURATION')
            else:
                result.update(_joint_profiles(units, right, supported, budget, capacity, joint_limit, state_limit,
                                              exact_type_introductions))
                if exact_type_introductions is not None:
                    result['pureTypeIntroductionsLowerBound'] = exact_type_introductions
        except _LimitExceeded as error:
            result.update(jointStatus='INCOMPLETE', jointReason=str(error))
    return result | dict(status='COMPLETE', hasRelaxedCover=bool(witnessed), supportedTypeMasks=kept,
                         excludedTypeMasks=removed, paretoRepresentatives=witnessed,
                         counts=dict(recipes=len(considered), testedTypeMasks=sum(map(len, considered.values())),
                                     supportedTypeMasks=sum(map(len, kept.values())),
                                     excludedTypeMasks=sum(map(len, removed.values())), paretoStates=len(witnessed)),
                         prefixStateCounts=prefix_sizes, suffixStateCounts=suffix_sizes)


def replay_type_cover(data, evidence):
    """Require the complete proof result to match a fresh deterministic replay."""
    provided = evidence['capacitySource'] == 'caller-supplied-upper-bounds'
    replay = pareto_type_cover(data, evidence['regions'], through=evidence['through'],
                               type_capacity_upper_ms=evidence['typeCapacityUpperMs'] if provided else None,
                               recipe_prep=evidence['recipePrep'], card_prep=evidence['cardPrep'],
                               state_limit=evidence['stateLimit'], joint_limit=evidence.get('jointLimit'),
                               exact_type_introductions=evidence.get('exactTypeIntroductions'))
    if replay['status'] != 'COMPLETE' or evidence != replay:
        raise ValueError('Two-region type-cover evidence does not match the complete replay')
    return replay['supportedTypeMasks']
