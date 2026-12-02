"""Two-stage CP route span bounds under saturated recipe introductions."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from scheduler import HOUR, MIN


@dataclass(frozen=True)
class CpFlowShopJob:
    first: tuple
    second: tuple
    first_ticks: int
    second_ticks: int
    transit_ticks: int


@dataclass(frozen=True)
class CpFlowShopBound:
    machine_type: str
    first_recipe: str
    second_recipe: str
    jobs: tuple
    transit_ticks: int
    johnson_ticks: int

    @property
    def minimum_span(self):
        return self.transit_ticks + self.johnson_ticks


def johnson_makespan(processing):
    """Return the optimal unconstrained two-machine flow-shop makespan."""
    jobs = tuple(processing)
    if any(type(first) is not int or type(second) is not int or first <= 0 or second <= 0
           for first, second in jobs):
        raise ValueError('Johnson processing durations must be positive integer ticks')
    front = sorted((first, second) for first, second in jobs if first <= second)
    back = sorted(((first, second) for first, second in jobs if first > second),
                  key=lambda job: (-job[1], job[0]))
    first_end = second_end = 0
    for first, second in (*front, *back):
        first_end += first
        second_end = max(first_end, second_end) + second
    return second_end


def saturated_flowshop_bounds(ctx, installed, duration_ticks, *, machine_types=None, minimum_jobs=2):
    """Collect mandatory consecutive CP pairs confined to the same machine type.

    The caller establishes saturation and absence of later fixed recipe
    resets. Each new (recipe, type) then has one physical machine. We use
    Lots with a singleton production type and omit carry-in recipes.
    """
    if type(minimum_jobs) is not int or minimum_jobs < 2:
        raise ValueError('A CP flow-shop bound needs at least two jobs')
    if installed is None:
        raise ValueError('CP flow-shop saturation requires the carried recipe mapping')
    by_type = defaultdict(list)
    for machine in ctx['machines']:
        if machine['available']:
            by_type[machine['type']].append(machine['id'])
    allowed = set(by_type) if machine_types is None else set(machine_types)
    carried = {kind: {installed[key] for key in devices}
               for kind, devices in by_type.items() if kind in allowed and all(installed.get(key) for key in devices)}
    groups = defaultdict(list)
    for lot in ctx['lots']:
        lot_types = set(lot['allowedTypes'])
        if len(lot_types) != 1 or lot.get('unscheduledReason'):
            continue
        kind = next(iter(lot_types))
        if kind not in carried:
            continue
        route = lot['ops']
        cp_indices = [index for index, (step, _, _) in enumerate(route) if step.startswith('CP')]
        for first, second in pairwise(cp_indices):
            first_recipe, second_recipe = route[first][1], route[second][1]
            if first_recipe == second_recipe or carried[kind].intersection((first_recipe, second_recipe)):
                continue
            before = duration_ticks(route[first][2] * MIN * lot['wafer'])
            after = duration_ticks(route[second][2] * MIN * lot['wafer'])
            waits = []
            for step, _, amount in route[first+1:second]:
                if step == 'QTIME1':
                    waits.append(duration_ticks(amount * MIN))
                elif step == 'BAKE':
                    # A lot releases at bake process end. The chamber retains cooldown.
                    waits.append(duration_ticks((amount + 2) * HOUR))
                else:
                    raise ValueError('Unknown operation between consecutive CP steps')
            if any(type(wait) is not int or wait < 0 for wait in waits):
                raise ValueError('Inter-stage processing needs nonnegative integer ticks')
            groups[kind, first_recipe, second_recipe].append(
                CpFlowShopJob((lot['key'], first), (lot['key'], second), before, after, sum(waits)))

    result = []
    for (kind, first, second), jobs in sorted(groups.items()):
        for transit in sorted({job.transit_ticks for job in jobs}):
            subset = tuple(job for job in jobs if job.transit_ticks >= transit)
            if len(subset) >= minimum_jobs:
                base = johnson_makespan((job.first_ticks, job.second_ticks) for job in subset)
                result.append(CpFlowShopBound(kind, first, second, subset, transit, base))
    return tuple(result)


def add_saturated_flowshop_bounds(model, routes, bounds):
    """Constrain span between pure upstream starts and downstream ends."""
    from exact_capacity_cuts import _bounds

    bounds = tuple(bounds)
    for bound in bounds:
        first_ops = [routes[lot][index] for lot, index in (job.first for job in bound.jobs)]
        second_ops = [routes[lot][index] for lot, index in (job.second for job in bound.jobs)]
        if any(getattr(op, 'present', None) is not None for op in (*first_ops, *second_ops)):
            raise ValueError('CP flow-shop bounds require mandatory operations')
        starts = [op.start for op in first_ops]
        ends = [op.end for op in second_ops]
        start_domain = list(zip(*map(_bounds, starts)))
        end_domain = list(zip(*map(_bounds, ends)))
        first = model.new_int_var(min(start_domain[0]), min(start_domain[1]), 'cp_flowshop_first')
        last = model.new_int_var(max(end_domain[0]), max(end_domain[1]), 'cp_flowshop_last')
        model.add_min_equality(first, starts)
        model.add_max_equality(last, ends)
        model.add(last >= first + bound.minimum_span)
    return {'flowshopBounds': len(bounds),
            'maximumFlowshopBoundTicks': max((bound.minimum_span for bound in bounds), default=0)}
