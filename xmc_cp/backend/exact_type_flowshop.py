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
    second_machine_type: str | None = None
    skipped_stages: bool = False

    @property
    def first_machine_type(self):
        return self.machine_type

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


def _route_job(lot, first, second, duration_ticks):
    route, wafers = lot['ops'], lot['wafer']
    before = duration_ticks(route[first][2] * MIN * wafers)
    after = duration_ticks(route[second][2] * MIN * wafers)
    waits = []
    for step, _, amount in route[first+1:second]:
        if step.startswith('CP'):
            waits.append(duration_ticks(amount * MIN * wafers))
        elif step == 'BAKE':
            # The Lot is released after process end. Cooldown only retains the chamber.
            waits.append(duration_ticks((amount + 2) * HOUR))
        elif step == 'QTIME1':
            waits.append(duration_ticks(amount * MIN))
        else:
            raise ValueError('Unknown operation between the selected CP stages')
    if any(type(wait) is not int or wait < 0 for wait in waits):
        raise ValueError('Inter-stage processing needs nonnegative integer ticks')
    return CpFlowShopJob((lot['key'], first), (lot['key'], second), before, after, sum(waits))


def _standalone_span(job):
    return job.first_ticks + job.transit_ticks + job.second_ticks


def saturated_flowshop_bounds(ctx, installed, duration_ticks, *, machine_types=None, minimum_jobs=2,
                              operation_types=None, include_skipped_stages=False):
    """Collect CP pairs with individually forced types.

    Consecutive CP pairs use the requested minimum cohort size. Optional
    skipped-stage pairs include single Lots and all mandatory transit work.

    The caller verifies that novel (recipe, type) pairs exhaust the
    changeover cap and that there are no later fixed recipe resets. A new
    pair on a second physical machine would need a second entry into its
    recipe. Each stage can therefore use its own common physical machine
    even when the two stages use different types.

    Optional ``operation_types`` maps ``(lot_key, op_index)`` to conservative
    possible type sets for the branch being modeled. Missing keys retain raw
    Lot eligibility. ``machine_types`` filters the endpoints of reported cuts
    after eligibility is established.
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
    groups, skipped = defaultdict(list), defaultdict(list)
    for lot in ctx['lots']:
        lot_types = set(lot['allowedTypes'])
        if lot.get('unscheduledReason') or (operation_types is None and len(lot_types) != 1):
            continue
        route = lot['ops']
        cp_indices = [index for index, (step, _, _) in enumerate(route) if step.startswith('CP')]
        forced = {}
        for index in cp_indices:
            modeled = None if operation_types is None else operation_types.get((lot['key'], index))
            if isinstance(modeled, (str, bytes)):
                raise ValueError('Operation type eligibility must be an iterable of complete type names')
            candidates = lot_types if modeled is None else lot_types.intersection(modeled)
            if len(candidates) == 1:
                kind, = candidates
                if kind in carried and route[index][1] not in carried[kind]:
                    forced[index] = kind, route[index][1]
        for first, second in pairwise(cp_indices):
            upstream, downstream = forced.get(first), forced.get(second)
            if upstream is None or downstream is None or upstream == downstream:
                continue
            groups[upstream, downstream].append(_route_job(lot, first, second, duration_ticks))
        if not include_skipped_stages:
            continue
        per_lot = {}
        for offset, first in enumerate(cp_indices):
            for second in cp_indices[offset+2:]:
                upstream, downstream = forced.get(first), forced.get(second)
                if upstream is None or downstream is None or upstream == downstream:
                    continue
                endpoints = upstream, downstream
                job = _route_job(lot, first, second, duration_ticks)
                # One Lot can have a repeated recipe. Represent it once per ordered
                # pair of segments so its resource occurrence is never counted twice.
                if endpoints not in per_lot or _standalone_span(job) > _standalone_span(per_lot[endpoints]):
                    per_lot[endpoints] = job
        for endpoints, job in per_lot.items():
            skipped[endpoints].append(job)

    result = []
    for collections, minimum, skipped_stages in ((groups, minimum_jobs, False), (skipped, 1, True)):
        for ((first_type, first_recipe), (second_type, second_recipe)), jobs in sorted(collections.items()):
            # Shifting every second-stage operation by the chosen common
            # transit threshold preserves its serial resource capacity.
            for transit in sorted({job.transit_ticks for job in jobs}):
                subset = tuple(job for job in jobs if job.transit_ticks >= transit)
                if len(subset) >= minimum:
                    base = johnson_makespan((job.first_ticks, job.second_ticks) for job in subset)
                    result.append(CpFlowShopBound(first_type, first_recipe, second_recipe, subset, transit, base,
                                                  second_type, skipped_stages))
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
            'skippedStageFlowshopBounds': sum(bound.skipped_stages for bound in bounds),
            'crossTypeFlowshopBounds': sum(bound.second_machine_type is not None
                                           and bound.first_machine_type != bound.second_machine_type for bound in bounds),
            'maximumFlowshopBoundTicks': max((bound.minimum_span for bound in bounds), default=0)}
