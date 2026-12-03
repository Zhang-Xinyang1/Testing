"""Complete physical owner partitions for a saturated CP type, with relaxed timing."""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from time import monotonic

from exact_typed_card_cover import minimum_card_mount


@dataclass(frozen=True)
class RecipeGroup:
    mask: int
    productive: int
    recipe_setup: int
    card_setup: int
    held_capacity: int
    flexible_carry_capacity: int


def _acyclic_subset(mask, predecessors):
    pending = mask
    while pending:
        ready = 0
        for index, guards in enumerate(predecessors):
            bit = 1 << index
            if pending & bit and not pending & guards:
                ready |= bit
        if not ready:
            return False
        pending ^= ready
    return True


def _group_start_bound(work, starts, finishes, predecessors, switch, month_end):
    """Latest initial-state release in the relaxation of the selected CP sequence."""
    @lru_cache(maxsize=None)
    def latest(pending):
        if not pending:
            return month_end
        choices = []
        for index, before in enumerate(predecessors):
            bit = 1 << index
            if not pending & bit or pending & before:
                continue
            later = latest(pending ^ bit)
            pure_start = min(finishes[index], later)-work[index]
            if pure_start >= starts[index]:
                choices.append(pure_start-switch)
        return max(choices, default=-1)

    return latest


def _ordered_card_mounts(recipes, requirements, predecessors, prices, initial_card):
    choices = tuple(tuple(sorted(requirements[recipe])) for recipe in recipes)

    @lru_cache(maxsize=None)
    def cost(pending, current_card):
        if not pending:
            return 0
        return min((prices[card] * (card != current_card) + cost(pending ^ (1 << index), card)
                    for index, before in enumerate(predecessors) if pending & (1 << index) and not pending & before
                    for card in choices[index]), default=float('inf'))

    return lambda mask: cost(mask, initial_card)


def enumerate_device_groups(*, recipes, work, requirements, card_costs, predecessors, allowed_mask,
                            capacity, recipe_setup, initial_card, fixed_carried_work=0, initial_idle=0,
                            flexible_carry=False, month_end=None, earliest=None, latest=None,
                            carried_ready=0, carried_deadline=None, ordered_cards=False):
    """Enumerate every work/owner group passing optimistic single-machine tests.

    ``work`` is mandatory indivisible aggregate processing for each novel recipe
    at this machine type. A real group pays at least one load of each recipe,
    may share cards within that physical device, and obeys precedence between
    whole recipe segments. The device may spend any remaining time on the
    common carried recipe when it starts with that state. This last allowance
    deliberately omits timing and exact allocation of the carried work.
    """
    if (len(recipes) != len(set(recipes)) or len(recipes) != len(work) or len(work) != len(predecessors)
            or any(value < 0 for value in (*work, capacity, recipe_setup, fixed_carried_work, initial_idle))):
        raise ValueError('Recipe groups need unique recipe names and consistent nonnegative integer work')
    eligible = [index for index in range(len(recipes)) if allowed_mask & (1 << index)]
    eligible.sort(key=lambda index: (-work[index], recipes[index]))
    mounting = {recipe: cards for recipe, cards in requirements.items() if initial_card not in cards}
    remaining = capacity-fixed_carried_work-initial_idle
    if remaining < 0:
        return ()
    if month_end is not None and (len(earliest or ()) != len(recipes) or len(latest or ()) != len(recipes)):
        raise ValueError('Group time windows must cover each novel recipe')
    carry_end = carried_ready + fixed_carried_work
    if carried_deadline is not None and carry_end > carried_deadline:
        return ()
    latest_start = (_group_start_bound(work, earliest, latest, predecessors, recipe_setup, month_end)
                    if month_end is not None else None)

    def set_cover_mount(mask):
        selected = [recipes[index] for index in eligible if mask & (1 << index)]
        return minimum_card_mount(mounting, card_costs, selected)
    mount = (_ordered_card_mounts(recipes, requirements, predecessors, card_costs, initial_card)
             if ordered_cards else set_cover_mount)

    def visit(position, mask, pure, setup):
        card_setup = mount(mask)
        use = pure+setup+card_setup
        if use > remaining:
            return
        residual = remaining-use
        if latest_start is not None:
            possible_start = latest_start(mask)
            if possible_start < carry_end:
                return
            residual = min(residual, possible_start)
        yield RecipeGroup(mask, pure, setup, card_setup, fixed_carried_work+initial_idle,
                          residual if flexible_carry else 0)
        for offset in range(position, len(eligible)):
            index = eligible[offset]
            next_mask = mask | (1 << index)
            next_pure, next_setup = pure+work[index], setup+recipe_setup
            if next_pure+next_setup+card_setup <= remaining and _acyclic_subset(next_mask, predecessors):
                yield from visit(offset+1, next_mask, next_pure, next_setup)

    return tuple(sorted(visit(0, 0, 0, 0), key=lambda group: group.mask))


def solve_exact_device_cover(groups_by_device, recipe_count, flexible_carry_minimum, *, wall_seconds, workers=1,
                             colocated_caps=()):
    """Find or disprove an exact cover of recipes by the enumerated physical groups."""
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    covered, flexible, selections = defaultdict(list), [], {}
    colocated = [[] for _ in colocated_caps]
    for device, groups in groups_by_device.items():
        choices = [model.new_bool_var(f'group_{device}_{choice}') for choice in range(len(groups))]
        selections[device] = choices
        model.add_exactly_one(choices)
        for key, group in zip(choices, groups, strict=True):
            for index in range(recipe_count):
                if group.mask & (1 << index):
                    covered[index].append(key)
            if group.flexible_carry_capacity:
                flexible.append(key * group.flexible_carry_capacity)
            for entries, (pairs, _) in zip(colocated, colocated_caps, strict=True):
                hits = sum(group.mask & pair == pair for pair in pairs)
                if hits:
                    entries.append(hits*key)
    for index in range(recipe_count):
        model.add_exactly_one(covered[index])
    model.add(sum(flexible) >= flexible_carry_minimum)
    for entries, (_, limit) in zip(colocated, colocated_caps, strict=True):
        model.add(sum(entries) <= limit)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = wall_seconds
    solver.parameters.num_workers = workers
    status = solver.solve(model)
    witness = None
    if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        witness = {device: next(i for i, key in enumerate(choices) if solver.boolean_value(key))
                   for device, choices in selections.items()}
    return dict(status=solver.status_name(status), branches=solver.num_branches, wallSeconds=solver.wall_time,
                groupChoices=witness)


def _smallest_missing_group(mask, available):
    for index in range(mask.bit_length()):
        reduced = mask & ~(1 << index)
        if reduced not in available:
            mask = reduced
    return mask


def solve_device_cover_cuts(groups_by_device, record, *, wall_seconds, workers=1):
    """Solve compact physical assignment with group checks added on demand.

    The enumerated valid groups are downward closed. Their initial-state
    capacity is nonincreasing under inclusion. Both facts follow from removing
    work and setup in each relaxation, and justify each incremental cut.
    """
    from ortools.sat.python import cp_model

    begin = monotonic()
    recipes = record['recipeOrder']
    work, setup = record['compulsoryProcessingMs'], record['recipeSetupMs']
    model = cp_model.CpModel()
    by_device, by_recipe, carry, allowed = {}, defaultdict(list), {}, {}
    for device, groups in groups_by_device.items():
        available = {group.mask: (index, group) for index, group in enumerate(groups)}
        if 0 not in available:
            return dict(status='INFEASIBLE', branches=0, wallSeconds=monotonic()-begin, groupChoices=None,
                        iterations=0, groupCuts=0, carryCuts=0)
        allowed[device] = available
        candidates = {index for group in groups for index in range(len(recipes)) if group.mask & (1 << index)}
        selected = {index: model.new_bool_var(f'owner_{device}_{index}') for index in sorted(candidates)}
        by_device[device] = selected
        for index, presence in selected.items():
            by_recipe[index].append(presence)
        initial_cap = available[0][1].flexible_carry_capacity
        carry[device] = model.new_int_var(0, initial_cap, f'initial_work_{device}')
        initial_card = record['initialCards'][device]
        cards = {card: model.new_bool_var(f'mount_{device}_{card}') for card in sorted(
            {choice for index in selected for choice in record['recipeCards'][recipes[index]]} - {initial_card})}
        for index, presence in selected.items():
            recipe_cards = record['recipeCards'][recipes[index]]
            if initial_card not in recipe_cards:
                model.add(sum(cards[card] for card in recipe_cards) >= presence)
        core_load = sum((work[index]+setup)*presence for index, presence in selected.items())
        mounting = sum(record['cardSetupMs'][card]*presence for card, presence in cards.items())
        used = available[0][1].held_capacity
        model.add(core_load + mounting + carry[device] <= record['deviceCapacityMs'][device]-used)
    for index in range(len(recipes)):
        model.add_exactly_one(by_recipe[index])
    model.add(sum(carry.values()) >= record['flexibleCarryMs'])
    for pairs, limit in record['colocatedCaps']:
        together = []
        for pair in pairs:
            indices = [index for index in range(len(recipes)) if pair & (1 << index)]
            for selected in by_device.values():
                if not all(index in selected for index in indices):
                    continue
                indicators = [selected[index] for index in indices]
                hit = model.new_bool_var('colocated_pair')
                model.add_min_equality(hit, indicators)
                together.append(hit)
        model.add(sum(together) <= limit)

    stats = dict(status='UNKNOWN', branches=0, groupChoices=None, iterations=0, groupCuts=0, carryCuts=0)
    while (remaining := wall_seconds-(monotonic()-begin)) > 0:
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.num_workers = workers
        status = solver.solve(model)
        stats['iterations'] += 1
        stats['branches'] += solver.num_branches
        if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            stats['status'] = solver.status_name(status)
            break
        chosen = {}
        for device, indicators in by_device.items():
            mask = sum(1 << index for index, var in indicators.items() if solver.boolean_value(var))
            if mask not in allowed[device]:
                missing = _smallest_missing_group(mask, allowed[device])
                model.add_bool_or([~var for index, var in indicators.items() if missing & (1 << index)])
                stats['groupCuts'] += 1
                continue
            index, group = allowed[device][mask]
            if solver.value(carry[device]) > group.flexible_carry_capacity:
                model.add(carry[device] <= group.flexible_carry_capacity).only_enforce_if(
                    [var for index, var in indicators.items() if mask & (1 << index)])
                stats['carryCuts'] += 1
                continue
            chosen[device] = index
        if chosen.keys() == by_device.keys():
            stats.update(status='OPTIMAL', groupChoices=chosen)
            break
    return dict(stats, wallSeconds=monotonic()-begin)


def build_device_group_cover(data, certificate, profile_sha, machine_type, flexible_recipe, late_wave=None,
                             ordered_cards=False):
    """Replay a certificate and generate a complete physical grouping relaxation for one profile."""
    from exact_profile_anchor_certificate import replay_profile_capacity_evidence

    replayed = replay_profile_capacity_evidence(data, certificate)
    return _groups_from_replayed_profile(data, replayed, profile_sha, machine_type, flexible_recipe,
                                         late_wave=late_wave, ordered_cards=ordered_cards)


def _groups_from_replayed_profile(data, evidence, profile_sha, machine_type, flexible_recipe, *, late_wave, ordered_cards):
    from exact_changeover_bound import _indices, _machines
    from exact_grid_device_capacity import grid_device_capacity_certificate
    from exact_profile_anchor_certificate import OPEN
    from exact_profile_calendar_pruning import _available_owner_work, _relative_calendars, _required_operations
    from exact_profile_prefix_idle import _anchor_states
    from exact_profile_route_prefix import _source_routes, profile_route_earliest
    from exact_saturated_shared_capacity import RECIPE_PREP, _digest, _prepare
    from input_rules import resolve_wip
    from platforms import normalize_platforms

    profile = next((row for row in evidence['profiles'] if row['profileSha256'] == profile_sha), None)
    if not profile or profile['outcome'] != OPEN or 'operationMachineDomains' not in profile:
        raise ValueError('The selected profile requires open source-replayed physical domains')
    prepared = _prepare(data, evidence['threshold'], evidence['regions'], False, use_joint_profiles=True, use_anchor_idle=True)
    calendar = grid_device_capacity_certificate(data)
    origin = calendar['originMs']
    final = calendar['lastMonthlyFinishMs']-origin
    source = normalize_platforms(data)
    source['wip'] = resolve_wip(source)
    machines, free = _machines(source, origin, calendar['monthEndMs']-origin)
    jobs = _required_operations(source, prepared, machines, free, origin, calendar['monthEndMs']-origin)
    devices = {row['id'] for row in machines if row['type'] == machine_type and row['available']}
    anchors = _anchor_states(machines, origin)
    if not devices or any(name not in anchors or not all(anchors[name][:2]) for name in devices):
        raise ValueError('Physical group coverage requires a known initial recipe and card on every eligible device')
    type_index = prepared.record['typeOrder'].index(machine_type)
    selection = profile['fixedJointProfile']
    used = {recipe for recipe, mask in zip(selection['recipeOrder'], selection['typeMasks'], strict=True)
            if mask & (1 << type_index)}
    carried = {recipe: devices & {prepared.machines[i] for i in _indices(prepared.carried.get(recipe, 0))}
               for recipe in used}
    fresh = tuple(sorted(recipe for recipe in used if not carried[recipe]))
    if flexible_recipe not in used or not carried[flexible_recipe] or any(
            len(names) > 1 for recipe, names in carried.items() if recipe != flexible_recipe):
        raise ValueError('Specify the only carried recipe whose processing can span multiple devices')
    domains = {(lot, index): set(names) for lot, index, names in profile['operationMachineDomains']}
    forced = defaultdict(list)
    for key, candidates in domains.items():
        if candidates <= devices:
            forced[jobs[key].recipe].append(key)
    if used - forced.keys():
        raise ValueError('Each selected recipe must have mandatory work for this type in the replayed profile')
    ready = profile_route_earliest(source, calendar, {key: (jobs[key].duration, names) for key, names in domains.items()})
    if ready.keys() != domains.keys() or any(not times for times in ready.values()):
        raise ValueError('The device groups require feasible optimistic clocks on every source operation')
    recipe_index = {recipe: index for index, recipe in enumerate(fresh)}
    predecessors = [0]*len(fresh)
    deadlines = {}
    for lot, _, _, route in _source_routes(source):
        tail = 0
        for index in range(len(route)-1, -1, -1):
            key = lot, index
            if key in jobs:
                deadlines[key] = final-tail
            tail += route[index][2]
        preceding = set()
        for index, (_, recipe, _) in enumerate(route):
            key = lot, index
            if key not in jobs or not domains[key] <= devices:
                continue
            if recipe in recipe_index:
                predecessors[recipe_index[recipe]] |= sum(1 << recipe_index[name] for name in preceding if name != recipe)
                preceding.add(recipe)
    work = tuple(sum(jobs[key].duration for key in forced[recipe]) for recipe in fresh)
    cards, _ = _available_owner_work(source, machines, calendar, anchors)
    requirements = {recipe: cards[recipe, machine_type] for recipe in fresh}
    from exact_ordinary_time_grid import _duration
    from changeovers import REFERENCE_MINUTES
    from scheduler import MIN

    configured = source.get('cardSetupMinutes') or {}
    prices = {card: _duration(configured.get(card, REFERENCE_MINUTES), MIN, 'Incoming card duration', allow_zero=True)
              for choices in requirements.values() for card in choices}
    all_iterations = profile['iterations'] + profile.get('ownerMountPropagation', {}).get('iterations', [])
    idle = defaultdict(int)
    for iteration in all_iterations:
        for witness in iteration.get('strengthenedIdle', ()):
            if witness['machineType'] == machine_type:
                recipe = witness['recipe']
                idle[recipe] = max(idle[recipe], witness['minimumIdleMs'])
    groups = {}
    for device in sorted(devices):
        carry, initial_card, carry_ready = anchors[device]
        carried_keys = forced[carry] if carry in used and carry != flexible_recipe else ()
        if carried_keys and carried[carry] != {device}:
            raise ValueError('Fixed carried work must have a unique known owner')
        allowed = sum(1 << i for i, recipe in enumerate(fresh) if all(device in ready[key] for key in forced[recipe]))
        groups[device] = enumerate_device_groups(
            recipes=fresh, work=work, requirements=requirements, card_costs=prices, predecessors=predecessors,
            allowed_mask=allowed, capacity=calendar['devices'][device]['chargedCapacityUpperMs'],
            recipe_setup=RECIPE_PREP, initial_card=initial_card,
            fixed_carried_work=sum(jobs[key].duration for key in carried_keys),
            initial_idle=idle[carry] if carried_keys else 0, flexible_carry=device in carried[flexible_recipe],
            month_end=final, earliest=tuple(min(ready[key].get(device, origin+final+1)-origin for key in forced[recipe])
                                            for recipe in fresh),
            latest=tuple(max(deadlines[key] for key in forced[recipe]) for recipe in fresh), carried_ready=carry_ready,
            carried_deadline=max((deadlines[key] for key in carried_keys), default=None), ordered_cards=ordered_cards)

    def pair_masks(pairs):
        return tuple(sum(1 << recipe_index[name] for name in pair) for pair in pairs)

    caps = []
    final_iteration = profile['iterations'][-1]
    if separate := final_iteration.get('ownerSeparation'):
        proof = separate['separation']
        if proof['machineType'] == machine_type:
            caps.append((pair_masks([(proof['earlierRecipe'], proof['laterRecipe'])]), 0))
    if chain := final_iteration.get('orderedOwnerChain'):
        proof = chain['separation']
        if proof['machineType'] == machine_type:
            caps.append((pair_masks(proof['orderedPairs']), len(proof['orderedPairs'])-1))
    wave_evidence = None
    if late_wave is not None:
        from exact_profile_anchor_certificate import _typed_recipes
        from exact_profile_late_wave import late_wave_anchor

        if (len(late_wave) != 2 or len(set(late_wave)) != 2 or not set(late_wave) <= recipe_index.keys()
                or evidence.get('prefixIdleAnchor') == [machine_type, flexible_recipe]):
            raise ValueError('Late-wave coverage requires two novel recipes and a distinct carried-state certificate')
        earlier_idle = _typed_recipes(prepared)[2].get((flexible_recipe, type_index), (0, ()))[0]
        charged = max(earlier_idle, idle[flexible_recipe])
        quantum = calendar['chargedWorkQuantumMs']
        refined = all_iterations[-1]
        deduction = {r['machineMask']: r for r in refined.get('regionalCohortLosses', ())}
        budgets = []
        for region in refined['capacitySteps'][-1]['regions']:
            mask = region['machineMask']
            names = {prepared.machines[index] for index in _indices(mask)}
            if not devices <= names:
                continue
            extra = deduction.get(mask, {})
            used = max([charged // quantum * quantum, *(r['chargedForStateMs'] for r in extra.get('witnesses', ())
                        if r['machineType'] == machine_type and r['recipe'] == flexible_recipe)])
            budgets.append((names, extra.get('remainingMs', region['remainingMs']), used))
        fixed, movable = _relative_calendars(calendar)
        first_cards = requirements[late_wave[0]]
        mounts = {name: min(prices[card] for card in first_cards) for name in devices
                  if anchors[name][1] not in first_cards}
        wave_evidence = late_wave_anchor(source_routes=_source_routes(source), jobs=jobs, domains=domains,
                                         device_type=devices, new_pair=late_wave, carried_recipe=flexible_recipe,
                                         possible_carriers=carried[flexible_recipe], earliest=ready, origin=origin,
                                         fixed=fixed, movable=movable, regions=budgets, quantum=quantum,
                                         initial_card_mounts=mounts)
        if wave_evidence:
            pair, = pair_masks([late_wave])
            supported_owners = {branch['assumedOwner'] for branch in wave_evidence.get('branches', ())
                                if not branch['excludes']}
            for device in groups.keys()-supported_owners:
                groups[device] = tuple(group for group in groups[device] if group.mask & pair != pair)
            wave_evidence['permittedCommonOwners'] = sorted(supported_owners)
            if wave_evidence['excluded']:
                caps.append(((pair,), 0))
    metadata = dict(inputSha256=evidence['inputSha256'], profileSha256=profile_sha, deviceType=machine_type,
                    profileIndex=profile['profileIndex'], profileEvidenceSha256=evidence['certificateSha256'],
                    recipeOrder=list(fresh), compulsoryProcessingMs=list(work), groupCounts={key: len(value) for key, value in groups.items()},
                    fixedCarries={recipe: sorted(names) for recipe, names in carried.items() if names and recipe != flexible_recipe},
                    flexibleCarryRecipe=flexible_recipe, flexibleCarryMs=sum(jobs[key].duration for key in forced[flexible_recipe]),
                    colocatedCaps=caps, recipeSetupMs=RECIPE_PREP, recipeCards={name: sorted(cards) for name, cards in requirements.items()},
                    initialCards={name: anchors[name][1] for name in sorted(devices)}, cardSetupMs=prices,
                    deviceCapacityMs={name: calendar['devices'][name]['chargedCapacityUpperMs'] for name in sorted(devices)},
                    orderedCardMounts=ordered_cards)
    metadata['groupsSha256'] = _digest({name: [tuple(vars(group).values()) for group in rows] for name, rows in groups.items()})
    if late_wave is not None:
        metadata.update(lateWave=list(late_wave), lateWaveEvidence=wave_evidence)
    return metadata, groups
