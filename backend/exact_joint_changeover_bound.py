"""Joint machine/recipe changeover relaxation at full in-month delivery.

An original solution assigns each CP operation to one machine. Map that
assignment to cluster counts and activate its machine/recipe pairs. Discard
setup and non-fixed reservations, allow fractional cluster counts, and keep
the pure processing capacity shared by every recipe on each machine.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
from math import ceil, isfinite
from time import monotonic

from exact_changeover_bound import (
    _fixed_recipe_events, _indices, _machine_masks, _machines, _processing_capacity,
    _recipe_occurrences, _required_work,
)
from input_rules import resolve_wip
from platforms import normalize_platforms
from scheduler import DAY, input_fingerprint, parse_date


_SCOPE = 'complete-production-domain-at-full-monthly-delivery'
_SCALE = 10**15
_MEMORY_LIMIT = 420 * 2**20


@dataclass(frozen=True)
class _Row:
    equality: bool
    rhs: int
    terms: tuple[tuple[int, int], ...]


def _checkpoints(horizon, period_days):
    stride = int(period_days * DAY)
    starts = range(stride, horizon, stride)
    points = (0, *starts, horizon)
    # Each row is individually valid. Retain the month, its prefixes and
    # suffixes, and separate consecutive periods without dense all-pair rows.
    windows = [(0, horizon)]
    windows.extend((0, point) for point in points[1:-1])
    windows.extend((point, horizon) for point in points[1:-1])
    windows.extend(zip(points, points[1:]))
    return tuple(dict.fromkeys(windows))


def _available(spans, begin, end):
    return sum(max(0, min(right, end) - max(left, begin)) for left, right in spans)


def _mandatory(work, begin, end):
    # A job cannot place more work before or after this interval than those
    # parts of its optimistic release-to-deadline span can accommodate.
    return max(0, work.duration - max(0, begin - work.release) - max(0, work.deadline - end))


class _Cover:
    def __init__(self, data, period_days):
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        start = parse_date(data['meta']['start'])
        stop = start + data['meta']['days'] * DAY
        horizon = ceil(stop - start)
        self.input_sha256 = input_fingerprint(data)
        self.period_days = period_days
        self.windows = _checkpoints(horizon, period_days)
        machines, self.free = _machines(data, start, horizon)
        groups, eligibility = _machine_masks(data, machines)
        self.work, self.wafers = _required_work(data, start, horizon, self.free, groups, eligibility)
        clusters = [(recipe, job, count)
                    for recipe, jobs in sorted(self.work.items()) for job, count in Counter(jobs).items()]
        states = {(machine, recipe) for recipe, job, _ in clusters for machine in _indices(job.machines)}
        used = sum(1 << machine for machine in {machine for machine, _ in states})
        fixed, allowances = _fixed_recipe_events(machines, start, stop, used)
        self.offset = sum(mask.bit_count() for mask in fixed.values()) - (
            allowances['firstCountedEventFreeAllowance'] + allowances['knownMachineRecipesBeforeMonth']
            + allowances['unknownFixedRecipeEventAllowance']
        )
        charged = sorted((machine, recipe) for machine, recipe in states
                         if not fixed.get(recipe, 0) & (1 << machine))
        self.activations = {state: index for index, state in enumerate(charged)}
        self.upper = [1] * len(self.activations)
        self.cluster_rows = []
        self.state_load = defaultdict(list)
        self.machine_load = defaultdict(list)
        for recipe, job, count in clusters:
            assigned = []
            for machine in _indices(job.machines):
                var = len(self.upper)
                self.upper.append(count)
                assigned.append((var, 1))
                self.state_load[machine, recipe].append((job, count, var))
                self.machine_load[machine].append((job, var))
            self.cluster_rows.append(_Row(True, count, tuple(assigned)))

        self.recipe_cuts = []
        for recipe, jobs in sorted(self.work.items()):
            witnesses = _recipe_occurrences(jobs, self.free, fixed.get(recipe, 0), groups.values())
            for witness in witnesses['disjointCapacityWitnesses']:
                required = witness['additionalMachinesLowerBound']
                if required:
                    terms = tuple((self.activations[machine, recipe], -1)
                                  for machine in witness['machineIndices'] if (machine, recipe) in self.activations)
                    self.recipe_cuts.append(_Row(False, -required, terms))

    def rows(self):
        yield from self.cluster_rows
        yield from self.recipe_cuts
        for (machine, recipe), active in self.activations.items():
            members = self.state_load[machine, recipe]
            for _, count, assignment in members:
                yield _Row(False, 0, ((assignment, 1), (active, -count)))
            terms = [(assignment, job.duration) for job, _, assignment in members if job.duration]
            capacity = _processing_capacity(self.work[recipe], self.free, machine)
            if terms:
                yield _Row(False, 0, (*terms, (active, -capacity)))
        for machine, entries in sorted(self.machine_load.items()):
            for begin, end in self.windows:
                terms = tuple((index, compulsory) for job, index in entries
                              if (compulsory := _mandatory(job, begin, end)) > 0)
                if terms:
                    yield _Row(False, _available(self.free[machine], begin, end), terms)

    def stats(self):
        digest = sha256(json.dumps((self.upper, len(self.activations), self.offset)).encode())
        rows = entries = 0
        for row in self.rows():
            digest.update(json.dumps((row.equality, row.rhs, row.terms)).encode())
            digest.update(b'\n')
            rows += 1
            entries += len(row.terms)
        # A sizing guard before building native objects. Record measured
        # process memory separately where the runner exposes it.
        expected = 128 * 2**20 + 640 * len(self.upper) + 512 * rows + 320 * entries
        return {
            'modelSha256': digest.hexdigest(), 'columns': len(self.upper),
            'activationColumns': len(self.activations), 'allocationClusters': len(self.cluster_rows),
            'rows': rows, 'nonzeros': entries, 'timeWindows': len(self.windows),
            'estimatedModelBytes': expected, 'analyticCoverLowerBound': max(
                0, self.offset + sum(-row.rhs for row in self.recipe_cuts)
            ),
        }


def _exact_dual(cover, scale, multipliers):
    """A rational inequality valid for any chosen (not necessarily optimal) dual."""
    if type(scale) is not int or scale <= 0:
        raise ValueError('Invalid certificate multiplier scale')
    if not all(type(index) is int and index >= 0 and type(value) is int for index, value in multipliers):
        raise ValueError('Invalid certificate multiplier entry')
    by_row = dict(multipliers)
    if len(by_row) != len(multipliers):
        raise ValueError('Duplicate certificate row')
    residual = [scale if i < len(cover.activations) else 0 for i in range(len(cover.upper))]
    numerator = cover.offset * scale
    count = 0
    for i, row in enumerate(cover.rows()):
        value = by_row.pop(i, 0)
        count += 1
        if value == 0:
            continue
        if value > 0 and not row.equality:
            raise ValueError('Upper-only rows require nonpositive multipliers')
        numerator += row.rhs * value
        for variable, coefficient in row.terms:
            residual[variable] -= value * coefficient
    if by_row:
        raise ValueError(f'Certificate cites a row outside the {count}-row model')

    # Remaining coefficients are bounded over the exact box for each
    # aggregated count, including negative reduced-cost corrections.
    numerator += sum(min(0, value) * upper for value, upper in zip(residual, cover.upper))
    return numerator, -(-numerator // scale)


def check_joint_changeover_dual(data, certificate):
    """Rebuild and verify a saved sparse rational certificate without a solver."""
    period = certificate['periodDays']
    if type(period) is not int or period <= 0:
        raise ValueError('Checkpoint period must be a positive integer')
    cover = _Cover(data, period)
    stats = cover.stats()
    if cover.input_sha256 != certificate['inputSha256'] or stats['modelSha256'] != certificate['modelSha256']:
        raise ValueError('Certificate belongs to a different frozen input or relaxation')
    numerator, integer = _exact_dual(cover, certificate['scale'], certificate['multipliers'])
    return {'numerator': numerator, 'denominator': certificate['scale'],
            'monthlyChangeoversLowerBound': max(integer, stats['analyticCoverLowerBound']),
            'scope': _SCOPE, 'requiredMonthlyWafers': cover.wafers}


def joint_full_delivery_changeover_bound(data, *, period_days=7, wall_seconds=12):
    """Solve a sparse LP, using only its replayable rational lower bound."""
    if type(period_days) is not int or period_days <= 0 or not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Positive checkpoint period and finite wall budget required')
    started = monotonic()
    cover = _Cover(data, period_days)
    stats = cover.stats()
    result = {**stats, 'scope': _SCOPE, 'inputSha256': cover.input_sha256,
              'requiredMonthlyWafers': cover.wafers, 'wallBudget': wall_seconds, 'periodDays': period_days,
              'monthlyChangeoversLowerBound': stats['analyticCoverLowerBound']}
    if stats['estimatedModelBytes'] > _MEMORY_LIMIT:
        return dict(result, status='MODEL_SIZE_GUARD', wallSeconds=monotonic() - started)

    from ortools.linear_solver import pywraplp

    solver = pywraplp.Solver.CreateSolver('GLOP')
    if solver is None:
        return dict(result, status='GLOP_UNAVAILABLE', wallSeconds=monotonic() - started)
    variables = [solver.NumVar(0, hi, '') for hi in cover.upper]
    constraints = []
    objective = solver.Objective()
    for variable in variables[:len(cover.activations)]:
        objective.SetCoefficient(variable, 1)
    objective.SetMinimization()
    for row in cover.rows():
        constraint = solver.RowConstraint(row.rhs if row.equality else -solver.infinity(), row.rhs, '')
        for column, value in row.terms:
            constraint.SetCoefficient(variables[column], value)
        constraints.append(constraint)
    result['modelSeconds'] = monotonic() - started
    remaining = wall_seconds - result['modelSeconds']
    if remaining <= 0:
        return dict(result, status='BUILD_BUDGET_EXHAUSTED', wallSeconds=monotonic() - started)
    solver.SetTimeLimit(max(1, int(1000 * remaining)))
    search_started = monotonic()
    status = solver.Solve()
    statuses = {solver.OPTIMAL: 'OPTIMAL', solver.FEASIBLE: 'FEASIBLE', solver.INFEASIBLE: 'INFEASIBLE',
                solver.UNBOUNDED: 'UNBOUNDED', solver.ABNORMAL: 'ABNORMAL', solver.NOT_SOLVED: 'NOT_SOLVED'}
    result.update(status=statuses.get(status, str(status)), engine=solver.SolverVersion(),
                  searchSeconds=monotonic() - search_started)
    if status in (solver.OPTIMAL, solver.FEASIBLE):
        multipliers = []
        for i, (row, constraint) in enumerate(zip(cover.rows(), constraints)):
            scaled = constraint.dual_value() * _SCALE
            if not isfinite(scaled):
                continue
            value = round(scaled)
            if value and (row.equality or value < 0):
                multipliers.append((i, value))
        numerator, integer = _exact_dual(cover, _SCALE, multipliers)
        result.update(
            relaxationPrimal=objective.Value() + cover.offset,
            certifiedRelaxationLowerBound={'numerator': numerator, 'denominator': _SCALE},
            monthlyChangeoversLowerBound=max(result['monthlyChangeoversLowerBound'], integer),
            dualCertificate={'inputSha256': cover.input_sha256, 'modelSha256': stats['modelSha256'],
                             'periodDays': period_days, 'scale': _SCALE, 'multipliers': multipliers},
        )
    result['wallSeconds'] = monotonic() - started
    return result
