"""Integer workload propagation on one saturated physical CP profile."""

from collections import defaultdict
from dataclasses import dataclass
from functools import reduce
from operator import and_, or_

from exact_changeover_bound import _indices


@dataclass(frozen=True)
class RequiredCp:
    recipe: str
    duration: int
    eligible: int


def _region_exclusions(jobs, domains, regions):
    masks = defaultdict(int)
    budgets = []
    for region, capacity, preparation_and_idle in regions:
        load = sum(jobs[key].duration for key, mask in domains.items() if not mask & ~region)
        remaining = capacity - preparation_and_idle - load
        budgets.append(dict(machineMask=region, capacityMs=capacity, forcedProcessingMs=load,
                            preparationAndIdleMs=preparation_and_idle, remainingMs=remaining))
        if remaining < 0:
            return masks, budgets, {'reason': 'regional-capacity', 'machineMask': region, 'remainingMs': remaining}
        for key, mask in domains.items():
            if mask & region and mask & ~region and jobs[key].duration > remaining:
                masks[key] |= region
    return masks, budgets, None


def _owner_exclusions(jobs, domains, type_masks, carried, owner_capacity):
    removals = defaultdict(int)
    by_recipe = defaultdict(list)
    for key, mask in domains.items():
        by_recipe[jobs[key].recipe].append((key, mask, jobs[key].duration))
    for recipe, operations in by_recipe.items():
        for machines in type_masks:
            if carried.get(recipe, 0) & machines:
                continue
            possible = [item for item in operations if item[1] & machines]
            if not possible:
                continue
            forced = [item for item in possible if not item[1] & ~machines]
            common = reduce(and_, (mask for _, mask, _ in forced), machines) if forced else (
                machines & reduce(or_, (mask for _, mask, _ in possible), 0))
            total = sum(duration for _, _, duration in forced)
            capacity = owner_capacity[recipe]
            owners = sum(1 << device for device in _indices(common) if capacity[device] >= total)
            if not owners:
                return removals, dict(reason='single-owner-capacity', recipe=recipe, machineMask=machines,
                                      forcedProcessingMs=total, eligibleOwnerMask=common)
            for key, mask, duration in possible:
                need = total + duration if mask & ~machines else total
                allowed = sum(1 << device for device in _indices(owners) if capacity[device] >= need)
                removals[key] |= mask & machines & ~allowed
    return removals, None


def tighten_profile_capacity(jobs, domains, regions, type_masks, carried, owner_capacity):
    """Find a fixed point of necessary regional and unique-owner restrictions.

    At saturation a novel recipe/type has a single physical owner. Every
    operation remaining only in a region contributes its entire processing
    time there. When an optional additional operation cannot fit in the
    residual capacity, all its choices inside that region can be removed.
    Each round uses the same verified domains before applying removals.
    """
    domains = dict(domains)
    history = []
    while True:
        if missing := next((key for key, mask in domains.items() if not mask), None):
            return domains, history, dict(reason='empty-operation-domain', operation=list(missing))
        remove, budgets, conflict = _region_exclusions(jobs, domains, regions)
        if conflict:
            history.append(dict(regions=budgets, tightenedOperations=0))
            return domains, history, conflict
        disallowed, conflict = _owner_exclusions(jobs, domains, type_masks, carried, owner_capacity)
        if conflict:
            history.append(dict(regions=budgets, tightenedOperations=0))
            return domains, history, conflict
        changes = {}
        for key in set(remove) | set(disallowed):
            old = domains[key]
            revised = old & ~(remove[key] | disallowed[key])
            if old != revised:
                changes[key] = revised
        history.append(dict(regions=budgets, tightenedOperations=len(changes)))
        if not changes:
            return domains, history, None
        domains.update(changes)
