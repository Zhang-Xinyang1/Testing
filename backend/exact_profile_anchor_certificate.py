"""Pure integer capacity certificates for individual saturated CP type profiles."""

from collections import Counter, defaultdict
from math import ceil

from exact_changeover_bound import _indices, _machine_masks, _machines, _required_work
from exact_saturated_shared_capacity import PROFILE_SCOPE, RECIPE_PREP, _digest, _joint_cover, _joint_selectors, _prepare
from exact_typed_card_cover import minimum_card_mount, type_card_requirements
from exact_weighted_changeover_bound import _carry, _type_mask
from exact_weighted_type_cover import _card_groups
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import DAY, parse_date


METHOD = 'saturated-joint-profile-anchor-capacity'
EXCLUDED = 'EXCLUDED_BY_CAPACITY'
OPEN = 'OPEN'


def _card_components(data, names, typed=False):
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    horizon = ceil(start + data['meta']['days'] * DAY - start)
    machines, free = _machines(data, start, horizon)
    groups, eligibility = _machine_masks(data, machines)
    work, _ = _required_work(data, start, horizon, free, groups, eligibility)
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    _, _, cards, unknown = _carry(machines, start, used, {name: i for i, name in enumerate(names)})
    masks = tuple(groups[name] for name in names)
    components, membership = _card_groups(data, machines, names, masks, work, cards, unknown, True)
    return components, membership, type_card_requirements(data, names, cards, unknown) if typed else None


def _typed_recipes(prepared):
    eligible = defaultdict(int)
    demand = defaultdict(Counter)
    groups = tuple(sum(1 << m for m, group in enumerate(prepared.machine_types) if group == i)
                   for i in range(len(prepared.record['typeOrder'])))
    for row in prepared.demands:
        eligible[row.recipe] |= row.eligible
        type_mask = _type_mask(row.eligible, groups)
        demand[row.recipe][type_mask] += row.duration * row.quantity
    carry_types = {recipe: _type_mask(mask, groups) for recipe, mask in prepared.carried.items()}
    per_device = {(recipe, machine): idle for machine, recipe, idle in prepared.anchor_idle}
    anchor = {}
    for recipe in sorted(prepared.supported):
        for kind in _indices(carry_types.get(recipe, 0)):
            pool = eligible[recipe] & prepared.carried[recipe] & groups[kind]
            devices = [{'machine': prepared.machines[m], 'idleMs': per_device.get((recipe, m), 0)}
                       for m in _indices(pool)]
            # A possible incumbent device with no positive lower bound must keep the minimum at zero.
            anchor[recipe, kind] = (min((item['idleMs'] for item in devices), default=0), devices)
    return demand, carry_types, anchor


def _capacity_rows(recipe_masks, demand, carried, anchor, components, membership, regions, typed_cards=None):
    new_types, mounted, idle = Counter(), 0, Counter()
    selected = defaultdict(set)
    blocked_recipe_count = 0
    for recipe, mask in recipe_masks.items():
        if any(not (eligible & mask) for eligible in demand[recipe]):
            blocked_recipe_count += 1
        old = carried.get(recipe, 0)
        for kind in _indices(mask):
            selected[kind].add(recipe)
            mounted |= membership.get((recipe, kind), 0)
            if old & (1 << kind):
                idle[kind] += anchor[recipe, kind][0]
            else:
                new_types[kind] += 1
    rows, typed_mounting = [], None
    if typed_cards is not None:
        requirements, costs = typed_cards
        typed_mounting = {kind: minimum_card_mount(requirements[kind], costs, recipes)
                          for kind, recipes in selected.items()}
    for names, region, capacity in regions:
        # Each observed recipe/type occurs in the real assignment. A job forced into this
        # region contributes its entire relaxed pure load. An empty assignment is kept open here.
        pure = sum(duration for recipe, mask in recipe_masks.items() for eligible, duration in demand[recipe].items()
                   if (chosen := eligible & mask) and not chosen & ~region)
        recipe_prep = RECIPE_PREP * sum(new_types[kind] for kind in _indices(region))
        old_card_prep = sum(components[bit][1] for bit in _indices(mounted) if region & (1 << components[bit][0]))
        new_card_prep = sum(typed_mounting.get(kind, 0) for kind in _indices(region)) if typed_mounting is not None else 0
        card_prep = max(old_card_prep, new_card_prep)
        anchor_ms = sum(idle[kind] for kind in _indices(region))
        total = pure + recipe_prep + card_prep + anchor_ms
        rows.append(dict(types=names, pureWorkMs=pure, newRecipePreparationMs=recipe_prep,
                         cardComponentMountMs=card_prep, anchoredIdleMs=anchor_ms, necessaryLoadMs=total,
                         capacityUpperMs=capacity, excessMs=total-capacity))
        if typed_cards is not None:
            rows[-1].update(legacyCardComponentMountMs=old_card_prep, typedCardMountMs=new_card_prep)
    return rows, sum(new_types.values()), blocked_recipe_count


def _grid_prefix_areas(data, areas):
    from exact_full_delivery_time_bound import _region_calendar
    from exact_ordinary_time_grid import ordinary_time_grid_certificate

    clock = ordinary_time_grid_certificate(data)
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    origin = clock['originMs']
    month_end = clock['monthEndMs']
    cutoff = month_end - clock['quantumMs']
    machines, _ = _machines(data, origin, month_end-origin)
    reduced, replay = [], []
    for region, mask, capacity in areas:
        devices = {row['id'] for row in machines if row['available'] and row['type'] in region}
        # All accepted grace delays are physically ordinary. Every scoring
        # operation and its preparation ends by the last strict grid tick.
        calendar = _region_calendar(data, {'borrowTwoWaferGrace': False}, devices, origin, cutoff)
        bound = min(capacity, calendar['capacityUpperMs'])
        reduced.append((region, mask, bound))
        replay.append(dict(types=region, originalCapacityUpperMs=capacity,
                           capacityUpperMs=bound, calendar=calendar))
    return reduced, dict(clock=clock, lastMonthlyFinishMs=cutoff, regions=replay)


def joint_profile_anchor_certificate(data, *, threshold, regions, typed_card_cover=False, prefix_idle_anchor=None,
                                     grid_prefix=False):
    """Recompute every source-derived row and exclude only strict capacity excesses."""
    if any(not row.get('cards') or any(not isinstance(card, str) or not card.strip() for card in row['cards'])
           for row in data.get('recipes', ())):
        raise ValueError('Profile capacity requires named production needle-card choices')
    prepared = _prepare(data, threshold, regions, False, use_joint_profiles=True, use_anchor_idle=True)
    source = _joint_selectors(prepared)
    names = prepared.record['typeOrder']
    cap = prepared.record['typeCapacityUpperMs']
    type_index = {name: i for i, name in enumerate(names)}
    areas = [(area, sum(1 << type_index[name] for name in area), sum(cap[name] for name in area))
             for area in prepared.record['regions']]
    grid_capacity = None
    if grid_prefix:
        areas, grid_capacity = _grid_prefix_areas(data, areas)
    demand, carried, anchor = _typed_recipes(prepared)
    components, membership, typed = _card_components(data, names, typed_card_cover)
    anchor_provenance = [dict(recipe=recipe, machineType=names[kind], minimumIdleMs=minimum, eligibleDevices=devices)
                         for (recipe, kind), (minimum, devices) in sorted(anchor.items())]
    prefix = None
    prefix_mins = {}
    if prefix_idle_anchor is not None:
        from exact_profile_prefix_idle import carried_recipe_prefix_idle

        kind, recipe = prefix_idle_anchor
        prefix = carried_recipe_prefix_idle(data, machine_type=kind, recipe=recipe, cover=_joint_cover(prepared))
        anchor_key = recipe, type_index[prefix['machineType']]
        if anchor_key not in anchor:
            raise ValueError('The prefix idle recipe is missing a supported carried state')
        old_idle, anchor_devices = anchor[anchor_key]
        prefix_mins = {row['recipeTypeMask']: max(old_idle, row['minimumIdleMs']) for row in prefix['maskWitnesses']}
    profiles = []
    for index, fixed in enumerate(source['profiles'], 1):
        selected = dict(zip(fixed['recipeOrder'], fixed['typeMasks']))
        carried_idle = anchor
        if prefix is not None and selected[recipe] in prefix_mins:
            carried_idle = dict(anchor)
            carried_idle[anchor_key] = prefix_mins[selected[recipe]], anchor_devices
        capacity_rows, introduced, blocked = _capacity_rows(selected, demand, carried, carried_idle,
                                                             components, membership, areas, typed)
        if introduced != threshold:
            raise ValueError('Source-derived joint row did not match the proved pure introduction threshold')
        record = dict(fixedJointProfile=fixed, profileIndex=index, profileSha256=fixed['profileSha256'],
                      outcome=EXCLUDED if any(row['excessMs'] > 0 for row in capacity_rows) else OPEN,
                      scope=PROFILE_SCOPE, threshold=threshold, completeMonthlyWafers=prepared.record['requiredMonthlyWafers'],
                      jointTableSha256=source['jointTableSha256'], pureTypeIntroductions=introduced,
                      recipesWithEmptyEligibility=blocked, regions=capacity_rows)
        profiles.append(record | {'evidenceSha256': _digest(record)})
    certificate = dict(method=METHOD, scope=PROFILE_SCOPE, inputSha256=source['inputSha256'], threshold=threshold,
                       regions=prepared.record['regions'], typeOrder=names, typeCapacityUpperMs=cap,
                       completeMonthlyWafers=prepared.record['requiredMonthlyWafers'],
                       jointTableSha256=source['jointTableSha256'], profileCount=len(profiles),
                       excludedProfileCount=sum(row['outcome'] == EXCLUDED for row in profiles),
                       anchorProvenance=anchor_provenance, profiles=profiles)
    if typed_card_cover:
        certificate['typedCardCover'] = True
    if prefix is not None:
        certificate.update(prefixIdleAnchor=[prefix['machineType'], prefix['recipe']], prefixIdleEvidence=prefix)
    if grid_capacity is not None:
        certificate['gridPrefixCapacity'] = grid_capacity
    if saturation := prepared.record.get('typeSaturation'):
        certificate['pureTypeSaturationEvidence'] = saturation | {'weights': list(saturation['weights'])}
    return certificate | {'certificateSha256': _digest(certificate)}


def replay_joint_profile_anchor_certificate(data, evidence):
    """Require exact source replay before any profile capacity result is reused."""
    candidate = joint_profile_anchor_certificate(data, threshold=evidence['threshold'], regions=evidence['regions'],
                                                 typed_card_cover=evidence.get('typedCardCover', False),
                                                 prefix_idle_anchor=evidence.get('prefixIdleAnchor'),
                                                 grid_prefix='gridPrefixCapacity' in evidence)
    if candidate != evidence:
        raise ValueError('The joint profile evidence differs from the exact source replay')
    return candidate


def profile_capacity_source(evidence):
    if evidence.get('method') == METHOD:
        return 'backend/exact_profile_anchor_certificate.py'
    from exact_profile_calendar_pruning import METHOD as propagation_method

    if evidence.get('method') == propagation_method:
        return 'backend/exact_profile_calendar_pruning.py'
    raise ValueError('Unknown joint-profile capacity evidence method')


def replay_profile_capacity_evidence(data, evidence):
    if evidence.get('method') == METHOD:
        return replay_joint_profile_anchor_certificate(data, evidence)
    from exact_profile_calendar_pruning import METHOD as propagation_method, replay_joint_profile_calendar_certificate

    if evidence.get('method') == propagation_method:
        return replay_joint_profile_calendar_certificate(data, evidence)
    raise ValueError('Unknown joint-profile capacity evidence method')
