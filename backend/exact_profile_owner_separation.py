"""Necessary card preparation when saturated recipe segments cannot share a device."""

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
