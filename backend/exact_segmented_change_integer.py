"""Integer start-bucket relaxation for anchored full-month CP delivery."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from math import floor, isfinite
from time import monotonic

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _indices, _machine_masks, _machines
from exact_segmented_change_bound import _known_run_bound
from input_rules import flow_product, resolve_wip, row_key
from platforms import normalize_platforms
from scheduler import DAY, HOUR, MIN, _parse_route, groups, input_fingerprint, parse_date


_NEGATIVE_INFINITY = -(2**63)


@dataclass(frozen=True)
class _Demand:
    recipe: str
    duration: int
    eligible: int
    buckets: tuple


def _demand(data, origin, edges, by_type, by_recipe):
    horizon = edges[-1]
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    jobs, wafers = {}, 0
    for index, row in enumerate(data['lots']):
        key = row_key(index)
        if key in excluded:
            continue
        wafer = row[3]
        if not isfinite(wafer) or wafer <= 0 or int(wafer) != wafer:
            raise ValueError('Segmented cover requires positive integral Lot quantities')
        wafers += int(wafer)
        route = _parse_route(data, flow_product(row[0], row[1], flows))
        if not route:
            raise ValueError('Segmented cover requires a route for every scorable Lot')
        allowed = sum(by_type.get(group, 0) for group in set(groups(row[2])))
        stages = []
        for step, recipe, amount in route:
            if step.startswith('CP') and recipe and recipe in by_recipe:
                stages.append((recipe, floor(amount * MIN * wafer)))
            elif step == 'BAKE':
                stages.append((None, floor((amount + 2) * HOUR)))
            elif step == 'QTIME1':
                stages.append((None, floor(amount * MIN)))
            else:
                raise ValueError('Segmented cover encountered an unsupported route operation')
        if any(duration < 0 for _, duration in stages):
            raise ValueError('Segmented cover requires nonnegative stage durations')
        # A negative release must still advance the initial QTIME before the
        # month fence is applied to the first real resource. Release and stage
        # durations round outwards. The final month fence is closed here.
        prefix = floor(parse_date(row[4]) - origin)
        suffix = sum(duration for _, duration in stages)
        for op, (recipe, duration) in enumerate(stages):
            first, last = max(0, prefix), horizon - suffix
            if recipe is not None:
                buckets = tuple(b for b, (left, right) in enumerate(zip(edges, edges[1:]))
                                if max(left, first) <= min(right, last))
                demand = _Demand(recipe, duration, allowed & by_recipe[recipe], buckets)
                jobs[key, op] = (demand, first, last)
            prefix += duration
            suffix -= duration
    return jobs, wafers


def _anchored_recipe(machine, origin, end):
    events = [(parse_date(row['start']), row.get('recipe')) for row in machine['wip']
              if parse_date(row['end']) >= origin and parse_date(row['start']) < end]
    if len(events) != 1 or not events[0][1] or events[0][0] >= origin:
        raise ValueError('Every eligible machine needs one known pre-month anchor and no in-month fixed CP event')
    return events[0][1]


def _overlap(begin, end, left, right):
    return max(0, min(end, right)-max(begin, left))


class _Rows:
    def __init__(self):
        self.bounds = []
        self.rows = []

    def var(self, upper=1, lower=0):
        column = len(self.bounds)
        self.bounds.append((lower, upper))
        return column

    def row(self, terms, upper, *, equal=False):
        terms = tuple(terms)
        self.rows.append((upper if equal else _NEGATIVE_INFINITY, upper, terms))

    def proto(self, model_type, threshold, costs):
        model = model_type()
        for low, high in self.bounds:
            model.variables.add(domain=[low, high])
        for low, high, terms in self.rows:
            linear = model.constraints.add().linear
            linear.vars.extend(index for index, _ in terms)
            linear.coeffs.extend(coefficient for _, coefficient in terms)
            linear.domain.extend((low, high))
        threshold_row = model.constraints.add().linear
        threshold_row.vars.extend(costs)
        threshold_row.coeffs.extend(1 for _ in costs)
        threshold_row.domain.extend((_NEGATIVE_INFINITY, threshold))
        return model

    def check(self, values):
        if len(values) != len(self.bounds) or any(type(value) is not int or not low <= value <= high
                for (low, high), value in zip(self.bounds, values)):
            raise ValueError('Invalid segmented integer variable domain')
        for index, (low, high, terms) in enumerate(self.rows):
            score = sum(values[column] * factor for column, factor in terms)
            if not low <= score <= high:
                raise ValueError(f'Segmented integer projection violates row {index}')


@dataclass(frozen=True)
class _States:
    entry: dict
    exit: dict
    used: dict
    stays: dict
    used_any: int
    introduced_any: int
    returned: int
    cost: int


class SegmentedIntegerCover:
    """Represent every full-delivery schedule in the declared known-anchor scope.

    Absolute route ordering is relaxed to safe prefix/suffix windows. Machine
    loads preserve mandatory overlap, while each bucket end state may be any
    used recipe. Candidate start clocks can cross bucket boundaries.
    """

    def __init__(self, data, *, period_days):
        if type(period_days) is not int or period_days <= 0:
            raise ValueError('period_days must be a positive integer')
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        self.origin = parse_date(data['meta']['start'])
        horizon = data['meta']['days'] * DAY
        if type(horizon) is not int or horizon <= 0:
            raise ValueError('Segmented cover requires a positive integral month length')
        self.edges = (*range(0, horizon, period_days * DAY), horizon)
        self.input_sha = input_fingerprint(data)
        self.period = period_days
        machines, free = _machines(data, self.origin, horizon)
        self.machine_ids = {machine['id']: index for index, machine in enumerate(machines)}
        self.jobs, self.wafers = _demand(data, self.origin, self.edges, *_machine_masks(data, machines))
        self.anchors = {machine: _anchored_recipe(machines[machine], self.origin, self.origin+horizon)
                        for machine in sorted({m for job, _, _ in self.jobs.values() for m in _indices(job.eligible)})}
        self.model = _Rows()
        self.columns, self.states, self.costs = {}, {}, []
        pooled = defaultdict(list)
        for demand, first, last in self.jobs.values():
            pooled[demand].append((first, last))
        self.group_count = len(pooled)
        by_recipe, by_machine = self._assignments(pooled, free)
        self._timing_states(by_recipe)
        for machine, assigned in by_machine.items():
            self._capacity(machine, assigned, free[machine])

    def _assignments(self, pooled, free):
        by_recipe, by_machine = defaultdict(list), defaultdict(list)
        for demand, endpoints in pooled.items():
            quantity = len(endpoints)
            first = min(lo for lo, _ in endpoints)
            last = max(hi for _, hi in endpoints)
            assigned = []
            for machine in _indices(demand.eligible):
                for bucket in demand.buckets:
                    left, right = self.edges[bucket:bucket+2]
                    lo, hi = max(first, left), min(last, right)
                    slots = [(max(lo, begin), min(hi, end-demand.duration)) for begin, end in free[machine]]
                    slots = [(a, b) for a, b in slots if a <= b]
                    if not slots:
                        continue
                    column = self.model.var(quantity)
                    assigned.append((column, 1))
                    self.columns[demand, machine, bucket] = column
                    by_recipe[machine, bucket, demand.recipe].append((column, quantity))
                    by_machine[machine].append((column, demand.duration, slots[0][0], slots[-1][1]))
            self.model.row(assigned, quantity, equal=True)
        return by_recipe, by_machine

    def _timing_states(self, by_recipe):
        by_machine = defaultdict(set)
        bucket_recipes = defaultdict(dict)
        for (machine, bucket, recipe), columns in by_recipe.items():
            by_machine[machine].add(recipe)
            bucket_recipes[machine, bucket][recipe] = columns
        for machine, recipes in sorted(by_machine.items()):
            anchor = self.anchors[machine]
            recipes = sorted(recipes | {anchor})
            entry = {recipe: self.model.var(int(recipe == anchor), int(recipe == anchor)) for recipe in recipes}
            for bucket in range(len(self.edges)-1):
                possibilities = bucket_recipes[machine, bucket]
                if not possibilities:
                    continue
                state = self._transition(entry, possibilities)
                self.states[machine, bucket] = state
                self.costs.append(state.cost)
                entry = state.exit

    def _transition(self, entry, possibilities):
        model = self.model
        exit = {recipe: model.var() for recipe in entry}
        model.row(((col, 1) for col in exit.values()), 1, equal=True)
        used, stays = {}, {}
        used_any, introduced_any, returned = (model.var() for _ in range(3))
        for recipe, columns in possibilities.items():
            used[recipe], stays[recipe] = flag, keep = model.var(), model.var()
            # Exact recipe use: positive integer production count iff flagged.
            model.row([*((col, 1) for col, _ in columns), (flag, -sum(size for _, size in columns))], 0)
            model.row([*((col, -1) for col, _ in columns), (flag, 1)], 0)
            model.row(((flag, 1), (used_any, -1)), 0)
            model.row(((keep, 1), (flag, -1)), 0)
            model.row(((keep, 1), (entry[recipe], -1)), 0)
            model.row(((entry[recipe], 1), (flag, 1), (keep, -1)), 1)
        model.row([*((col, -1) for col in used.values()), (used_any, 1)], 0)
        introduced = [*((col, 1) for col in used.values()), *((col, -1) for col in stays.values())]
        model.row([*introduced, (introduced_any, -len(used))], 0)
        model.row([*((col, -factor) for col, factor in introduced), (introduced_any, 1)], 0)
        for recipe, last in exit.items():
            # A nonempty period ends at a used recipe. With no work it carries
            # its entry state without making a free change.
            optional_use = [(used[recipe], -1)] if recipe in used else []
            model.row([(last, 1), (used_any, 1), *optional_use], 1)
            model.row(((last, 1), (entry[recipe], -1), (used_any, -1)), 0)
            model.row(((entry[recipe], 1), (last, 1), (introduced_any, 1), (returned, -1)), 2)
        cost = model.var(len(used)+1)
        model.row([*introduced, (returned, 1), (cost, -1)], 0, equal=True)
        return _States(entry, exit, used, stays, used_any, introduced_any, returned, cost)

    def _capacity(self, machine, assigned, spans):
        horizon = self.edges[-1]
        whole = [(column, duration) for column, duration, _, _ in assigned if duration]
        whole.extend((state.cost, REFERENCE_MINUTES * MIN) for (m, _), state in self.states.items() if m == machine)
        self.model.row(whole, sum(right-left for left, right in spans))
        for left, right in zip(self.edges, self.edges[1:]):
            if (left, right) == (0, horizon):
                continue
            load = []
            for column, duration, lo, hi in assigned:
                mandatory = min(_overlap(lo, lo+duration, left, right), _overlap(hi, hi+duration, left, right))
                if mandatory:
                    load.append((column, mandatory))
            self.model.row(load, sum(_overlap(a, b, left, right) for a, b in spans))

    def profile(self):
        nonzeros = sum(len(terms) for _, _, terms in self.model.rows)
        return dict(scope='known-anchor-complete-production-domain-at-full-monthly-delivery',
                    periodDays=self.period, inputSha256=self.input_sha, requiredMonthlyWafers=self.wafers,
                    mandatoryCpOperations=len(self.jobs), demandGroups=self.group_count, anchoredMachines=len(self.anchors),
                    groupedStartChoices=len(self.columns), stateBuckets=len(self.states), variables=len(self.model.bounds),
                    rows=len(self.model.rows)+1, nonzeros=nonzeros+len(self.costs),
                    estimatedModelBytes=448*len(self.model.rows)+288*nonzeros+128*len(self.model.bounds))

    def project(self, schedule):
        if schedule['changeovers']['inputSha256'] != self.input_sha or schedule['metrics']['completedWafers'] != self.wafers:
            raise ValueError('Expected a full-delivery schedule for this same frozen input')
        values = [low for low, _ in self.model.bounds]
        observed, seen = defaultdict(list), set()
        for task in schedule['cpTasks']:
            key = task['lotKey'], task['opIndex']
            if key not in self.jobs or key in seen:
                raise ValueError('Projected schedule has unknown or duplicate CP operation')
            seen.add(key)
            demand, first, last = self.jobs[key]
            machine = self.machine_ids[task['machine']]
            start = task['start']-self.origin
            bucket = bisect_right(self.edges, start)-1
            choice = self.columns.get((demand, machine, bucket))
            if choice is None or task['recipe'] != demand.recipe or not first <= start <= last:
                raise ValueError('Projected schedule has no compatible optimistic start choice')
            values[choice] += 1
            observed[machine, bucket].append((start, task['recipe']))
        if seen != self.jobs.keys():
            raise ValueError('Projected schedule omitted mandatory CP operations')
        carry = dict(self.anchors)
        for (machine, bucket), state in self.states.items():
            entry = carry[machine]
            sequence = sorted(observed[machine, bucket])
            exit = sequence[-1][1] if sequence else entry
            carry[machine] = exit
            recipes = {recipe for _, recipe in sequence}
            new_recipes = recipes - {entry}
            values[state.exit[exit]] = 1
            values[state.used_any] = int(bool(sequence))
            values[state.introduced_any] = int(bool(new_recipes))
            values[state.returned] = int(bool(new_recipes) and exit == entry)
            values[state.cost] = _known_run_bound(entry, exit, recipes)
            for recipe in recipes:
                values[state.used[recipe]] = 1
                values[state.stays[recipe]] = int(recipe == entry)
        self.model.check(values)
        cost = sum(values[column] for column in self.costs)
        if cost > schedule['metrics']['changeovers']:
            raise ValueError('Projected recipe bound exceeds the original changeover score')
        return self.profile() | dict(status='VERIFIED_ORIGINAL_SCHEDULE_PROJECTION', projectedCost=cost,
                                     originalMonthlyChanges=schedule['metrics']['changeovers'])


def segmented_integer_threshold(data, *, period_days, threshold, wall_seconds, memory_mib=512, progress=None):
    """Test a threshold with a guarded single-worker integer feasibility solve."""
    if type(threshold) is not int or threshold < 0 or not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Expected a nonnegative integer threshold and positive finite wall budget')
    if type(memory_mib) is not int or not 1 <= memory_mib <= 512:
        raise ValueError('Memory budget must be between 1 and 512 MiB')
    started = monotonic()
    cover = SegmentedIntegerCover(data, period_days=period_days)
    record = cover.profile() | dict(threshold=threshold, wallBudget=wall_seconds, nativeMemoryMiB=memory_mib,
                                    provedNoOriginalScheduleAtOrBelowThreshold=False, monthlyChangeoversLowerBound=0)
    if record['estimatedModelBytes'] > min(420, memory_mib) * 2**20:
        return record | dict(status='MODEL_SIZE_GUARD', wallSeconds=monotonic()-started)
    if progress:
        progress(record | dict(status='NATIVE_NOT_COMPLETED', phase='building-native-model'))
    from ortools import __version__ as ortools_version
    from ortools.sat import cp_model_pb2, sat_parameters_pb2
    from ortools.sat.python import cp_model_helper

    proto = cover.model.proto(cp_model_pb2.CpModelProto, threshold, cover.costs)
    record['nativeModelSha256'] = sha256(proto.SerializeToString(deterministic=True)).hexdigest()
    record['buildSeconds'] = monotonic()-started
    remaining = wall_seconds-record['buildSeconds']
    if remaining <= 0:
        return record | dict(status='BUILD_BUDGET_EXHAUSTED', wallSeconds=monotonic()-started)
    record['solverVersion'] = ortools_version
    parameters = sat_parameters_pb2.SatParameters(num_workers=1, random_seed=0, symmetry_level=0,
                                                   linearization_level=1, max_time_in_seconds=remaining,
                                                   max_memory_in_mb=memory_mib)
    record['solverParameters'] = {'workers': 1, 'seed': 0, 'symmetryLevel': 0, 'linearizationLevel': 1}
    helper = cp_model_helper.SolveWrapper()
    helper.set_parameters(parameters)
    if progress:
        progress(record | dict(status='NATIVE_NOT_COMPLETED', phase='native-search'))
    search = monotonic()
    response = helper.solve(proto)
    record.update(status=cp_model_pb2.CpSolverStatus.Name(response.status), solverSeconds=monotonic()-search,
                  branches=response.num_branches, solutionInfo=response.solution_info, wallSeconds=monotonic()-started)
    if response.status == cp_model_pb2.INFEASIBLE:
        record.update(provedNoOriginalScheduleAtOrBelowThreshold=True, monthlyChangeoversLowerBound=threshold+1)
    elif response.status in (cp_model_pb2.OPTIMAL, cp_model_pb2.FEASIBLE):
        values = list(response.solution)
        cover.model.check(values)
        cost = sum(values[column] for column in cover.costs)
        if cost > threshold:
            raise ValueError('Integer assignment violates the threshold')
        record.update(relaxedAssignmentCost=cost, arithmeticReplay=True)
    return record
