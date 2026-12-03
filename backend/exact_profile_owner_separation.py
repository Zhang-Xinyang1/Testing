"""Necessary card preparation when saturated recipe segments cannot share a device."""

from collections import defaultdict

from exact_changeover_bound import _indices
from exact_profile_prefix_idle import maximum_prefix_idle
from exact_saturated_shared_capacity import RECIPE_PREP
from exact_typed_card_cover import minimum_card_mount
from exact_weighted_changeover_bound import _components


def _forced_route_starts(routes, jobs, domains, machine_type):
    for lot, _, _, route in routes:
        elapsed, operations = 0, []
        for index, (_, recipe, duration) in enumerate(route):
            key = lot, index
            if key in jobs and not domains[key] & ~machine_type:
                operations.append((recipe, key, elapsed))
            elapsed += duration
        if operations:
            yield operations


def separate_recipe_owners(rule, *, routes, jobs, domains, earliest, machine_type, recipe_carriers, idle,
                           regional_slack, fixed, movable, origin, device_names, quantum):
    """Prove a contradiction under a common owner for two new physical segments.

    The base profile must already prove saturation. In that case each new
    recipe occupies one uninterrupted state on one physical owner of this
    type. Every operation forced to a carried recipe uses a known initial
    device which cannot leave its state and return. The regional slack uses
    pure processing forced into this same type by these exact domains.
    """
    kind, first, second, carried = rule
    if recipe_carriers.get(first, 0) & machine_type or recipe_carriers.get(second, 0) & machine_type:
        return None
    carriers = recipe_carriers.get(carried, 0) & machine_type
    if not carriers or regional_slack < 0:
        return None
    ordered = tuple(_forced_route_starts(routes, jobs, domains, machine_type))
    first_work = sum(jobs[key].duration for route in ordered for recipe, key, _ in route if recipe == first)
    precedences = [(left, right) for route in ordered for i, (recipe, left, _) in enumerate(route)
                   if recipe == first for other, right, _ in route[i+1:] if other == second]
    if not precedences:
        return None
    carried_work = [key for route in ordered for recipe, key, _ in route if recipe == carried]
    for route in ordered:
        for i, (recipe, left, left_elapsed) in enumerate(route):
            if recipe != second:
                continue
            for other, right, elapsed in route[i+1:]:
                if other != carried or domains[right] & ~carriers:
                    continue
                cutoff = first_work + RECIPE_PREP + elapsed - left_elapsed
                evidence = []
                for index in _indices(domains[right]):
                    device = device_names[index]
                    supply = [(earliest[key][device]-origin, jobs[key].duration) for key in carried_work
                              if device in earliest[key]]
                    prefix = maximum_prefix_idle(fixed[device], movable.get(device, ()), supply, cutoff)
                    evidence.append(dict(machine=device, **prefix))
                loss = min(row['idleLowerMs'] for row in evidence)
                extra = loss // quantum * quantum - idle // quantum * quantum
                if extra > regional_slack:
                    before, after = precedences[0]
                    return dict(machineType=kind, earlierRecipe=first, laterRecipe=second, carriedRecipe=carried,
                                orderingWitness=[list(before), list(after)], firstRecipeWorkMs=first_work,
                                earliestTargetStartIfSharedMs=cutoff, delayWitness=[list(left), list(right)],
                                capacityLossIfSharedMs=loss, existingIdleMs=idle, extraLossIfSharedMs=extra,
                                regionRemainingMs=regional_slack, carrierWitnesses=evidence)
    return None


def separated_component_charge(requirements, costs, selected, first, second):
    """Tighten the typed card cover when the two recipes have distinct owners.

    Both recipes must demand cards absent from all initial devices of the type.
    For an isolated pair component, these two mounts are disjoint from every
    other component's charges. Zero-cost, free, or unproved mounts cannot
    increase the bound.
    """
    needed = {recipe: requirements[recipe] for recipe in selected if recipe in requirements}
    pair = {first, second}
    if not any(set(recipes) == pair for recipes, _ in _components(needed, needed.keys(), True)):
        return None
    before = minimum_card_mount(needed, costs, pair)
    after = sum(min(costs[card] for card in needed[recipe]) for recipe in pair)
    return dict(componentRecipes=sorted(pair), typeMountLowerMs=before, distinctOwnerMountLowerMs=after,
                extraTypedMountMs=after-before)


def _release_envelope(keys, starts, jobs):
    volumes = defaultdict(int)
    for key in keys:
        volumes[starts[key]] += jobs[key].duration
    accumulated = 0
    bound = (0, 0, 0)
    for release, volume in sorted(volumes.items(), reverse=True):
        accumulated += volume
        bound = max(bound, (release+accumulated, release, accumulated))
    return bound


def _route_start_bounds(routes, jobs, domains, earliest, machine_type, origin, pairs):
    """Propagate all-before-all timing under a finite list of co-location hypotheses."""
    route_offsets = []
    by_recipe = defaultdict(list)
    for lot, _, _, route in routes:
        offsets, elapsed = [], 0
        for index, (_, recipe, duration) in enumerate(route):
            key = lot, index
            if key in jobs:
                offsets.append((key, elapsed))
                if not domains[key] & ~machine_type:
                    by_recipe[recipe].append(key)
            elapsed += duration
        if offsets:
            route_offsets.append(offsets)
    for first, second in pairs:
        if not any(left[0] == right[0] and left[1] < right[1]
                   for left in by_recipe[first] for right in by_recipe[second]):
            return None, ()
    starts = {key: min(choices.values())-origin for key, choices in earliest.items()}
    trace = []
    # Any finite number of monotone passes gives valid implications. The cap
    # keeps cyclic hypotheses bounded without treating iteration as a proof.
    for _ in range(2*len(pairs)+2):
        for route in route_offsets:
            first_key, first_elapsed = route[0]
            delay = starts[first_key]-first_elapsed
            for key, elapsed in route:
                starts[key] = max(starts[key], elapsed+delay)
                delay = starts[key]-elapsed
        envelope = []
        changed = False
        for first, second in pairs:
            finish, release, work = _release_envelope(by_recipe[first], starts, jobs)
            first_start = finish + RECIPE_PREP
            envelope.append(dict(firstRecipe=first, secondRecipe=second, releaseThresholdMs=release,
                                 processingAtOrAfterThresholdMs=work, earliestSecondStartMs=first_start))
            for key in by_recipe[second]:
                if first_start > starts[key]:
                    starts[key] = first_start
                    changed = True
        trace.append(envelope)
        if not changed:
            break
    return starts, trace


def separate_some_recipe_owners(rule, *, routes, jobs, domains, earliest, machine_type, recipe_carriers,
                               idle, regional_slack, fixed, movable, origin, device_names, quantum):
    """Disprove simultaneous co-location for both ordered pairs on this type."""
    kind, first, second, third, fourth, carried = rule
    pairs = ((first, second), (third, fourth))
    if any(recipe_carriers.get(recipe, 0) & machine_type for pair in pairs for recipe in pair):
        return None
    carriers = recipe_carriers.get(carried, 0) & machine_type
    if not carriers or regional_slack < 0:
        return None
    targets = [key for key, job in jobs.items() if job.recipe == carried and not domains[key] & ~machine_type]
    valid = [key for key in targets if not domains[key] & ~carriers]
    if not valid:
        return None
    starts, trace = _route_start_bounds(routes, jobs, domains, earliest, machine_type, origin, pairs)
    if starts is None:
        return None
    decision, witnesses = None, None
    largest = -1
    for key in valid:
        evidence = []
        for index in _indices(domains[key]):
            device = device_names[index]
            supply = [(max(starts[op], earliest[op][device]-origin), jobs[op].duration) for op in targets
                      if device in earliest[op]]
            cutoff = max(starts[key], earliest[key][device]-origin)
            prefix = maximum_prefix_idle(fixed[device], movable.get(device, ()), supply, cutoff)
            evidence.append(dict(machine=device, earliestTargetStartMs=cutoff, **prefix))
        loss = min(row['idleLowerMs'] for row in evidence)
        if loss > largest:
            largest, decision, witnesses = loss, key, evidence
    extra = largest // quantum * quantum - idle // quantum * quantum
    if extra <= regional_slack:
        return None
    return dict(machineType=kind, orderedPairs=[list(pair) for pair in pairs], carriedRecipe=carried,
                impactedOperation=list(decision), carriedStartLowerMs=starts[decision],
                envelopeIterations=trace, capacityLossIfBothSharedMs=largest, existingIdleMs=idle,
                extraLossIfBothSharedMs=extra, regionRemainingMs=regional_slack, carrierWitnesses=witnesses)
