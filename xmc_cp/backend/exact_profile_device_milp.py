"""SCIP/CBC comparison for one replayed saturated CP joint profile."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import ceil, floor, gcd, isfinite
from time import monotonic

from borrow_rules import nominal_window
from exact_changeover_bound import _free_spans, _indices, _machine_masks, _machines
from exact_profile_anchor_certificate import _card_components
from exact_saturated_shared_capacity import RECIPE_PREP, _digest, _fix_joint_profile, _prepare
from exact_typed_card_cover import minimum_card_mount
from exact_type_flowshop import saturated_flowshop_bounds
from exact_upper_bound import _calendar
from input_rules import flow_product, resolve_wip, row_key
from platforms import normalize_platforms
from scheduler import DAY, HOUR, MIN, _parse_route, calendar_snapshot, groups, local_day, parse_date


METHOD = 'saturated-fixed-profile-device-milp'
ENGINES = ('SCIP', 'CBC')


@dataclass(frozen=True)
class _Demand:
    recipe: str
    candidates: int
    duration: int
    quantity: int
    release: int = 0
    deadline: int = 0


@dataclass(frozen=True)
class _Row:
    lower: int | None
    upper: int | None
    terms: tuple
    kind: str


class _IntegerMatrix:
    def __init__(self):
        self.variables = []
        self.rows = []

    def variable(self, upper, name, binary=False):
        index = len(self.variables)
        self.variables.append((upper, name, binary))
        return index

    def add(self, terms, kind, *, lower=None, upper=None):
        coefficients = Counter()
        for index, coefficient in terms:
            coefficients[index] += coefficient
        terms = tuple(sorted((index, value) for index, value in coefficients.items() if value))
        if not terms and (lower is None or lower <= 0) and (upper is None or upper >= 0):
            return
        divisor = gcd(*(value for _, value in terms)) or 1
        # The left side has integer variables and is a multiple of the row divisor.
        if lower is not None:
            lower = -(-lower // divisor)
        if upper is not None:
            upper //= divisor
        self.rows.append(_Row(lower, upper, tuple((index, value//divisor) for index, value in terms), kind))

    def summary(self):
        return dict(variables=len(self.variables), binaryVariables=sum(binary for _, _, binary in self.variables),
                    constraints=len(self.rows), constraintsByKind=dict(Counter(row.kind for row in self.rows)),
                    matrixSha256=_digest(dict(variables=self.variables,
                                              rows=[(row.lower, row.upper, row.terms, row.kind) for row in self.rows])))

    def verify(self, sparse):
        values = [0]*len(self.variables)
        seen = set()
        for entry in sparse:
            if (not isinstance(entry, list) or len(entry) != 2 or not all(type(item) is int for item in entry)):
                raise ValueError('MILP witness must contain integer index and value pairs')
            index, value = entry
            if not 0 <= index < len(values) or index in seen or not 0 < value <= self.variables[index][0]:
                raise ValueError('MILP witness violates a variable bound or repeats a variable')
            seen.add(index)
            values[index] = value
        for number, row in enumerate(self.rows):
            lhs = sum(values[index]*coefficient for index, coefficient in row.terms)
            if (row.lower is not None and lhs < row.lower) or (row.upper is not None and lhs > row.upper):
                raise ValueError(f'MILP witness violates integer row {number} ({row.kind})')
        return {'checkedRows': len(self.rows), 'nonzeroVariables': len(seen), 'integerFeasibleInRelaxation': True}


def _forced(p, r, d, a, b):
    return max(0, p-max(0, a-r)-max(0, d-b))


def _forward(slots, first, duration, horizon):
    return next((max(first, a)+duration for a, b in slots if max(first, a)+duration <= b), horizon+1)


def _backward(slots, last, duration):
    return next((min(last, b)-duration for a, b in reversed(slots) if min(last, b)-duration >= a), -1)


def _observations(data, prepared, leaf):
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    origin = parse_date(data['meta']['start'])
    horizon = ceil(origin + data['meta']['days']*DAY-origin)
    machines, slots = _machines(data, origin, horizon)
    assert tuple(machine['id'] for machine in machines) == prepared.machines
    type_machines, qualification = _machine_masks(data, machines)
    available = defaultdict(int)
    for demand in prepared.demands:
        available[demand.recipe] |= demand.eligible
    permitted = {recipe: available[recipe] & sum(type_machines[prepared.record['typeOrder'][kind]]
                                                for kind in _indices(mask)) for recipe, mask in leaf.items()}
    excluded = {item['lotKey'] for item in data['wip']}
    excluded.update(item['lotKey'] for item in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    observations, lots = {}, []
    empty = 0
    flows = data.get('flows') or {}
    for i, lot in enumerate(data['lots']):
        key = row_key(i)
        if key in excluded:
            continue
        ops = _parse_route(data, flow_product(lot[0], lot[1], flows))
        lot_types = groups(lot[2])
        lot_machines = sum(type_machines.get(kind, 0) for kind in lot_types)
        tagged = []
        first, early = floor(parse_date(lot[4])-origin), []
        for index, (step, recipe, amount) in enumerate(ops):
            if step.startswith('CP'):
                duration = floor(amount*MIN*lot[3])
                possible = lot_machines & qualification[recipe] & permitted[recipe]
                end = min((_forward(slots[m], max(0, first), duration, horizon) for m in _indices(possible)),
                          default=horizon+1)
            elif step == 'BAKE':
                possible, duration = 0, floor((amount+2)*HOUR)
                end = max(0, first)+duration
            else:
                possible, duration = 0, floor(amount*MIN)
                end = first+duration
            tagged.append((index, step, recipe, duration, possible))
            early.append(end-duration)
            first = end
        last, late = horizon, []
        for _, step, _, duration, possible in reversed(tagged):
            begin = (max((_backward(slots[m], last, duration) for m in _indices(possible)), default=-1)
                     if step.startswith('CP') else last-duration)
            late.append(begin+duration)
            last = begin
        lots.append(dict(key=key, allowedTypes=lot_types, ops=ops, wafer=lot[3]))
        if first > horizon:
            empty += 1
        for (index, step, recipe, duration, possible), r, d in zip(tagged, early, reversed(late)):
            if step.startswith('CP'):
                candidates = sum(1 << m for m in _indices(possible) if _forward(slots[m], r, duration, horizon) <= d)
                observations[key, index] = _Demand(recipe, candidates, duration, 1, r, d)
    return data, origin, horizon, machines, slots, lots, observations, empty


def _movable_windows(data, origin):
    movable = defaultdict(list)
    for item in data.get('pm') or ():
        if not item.get('start'):
            movable[item['eqp']].append((floor(item['hours']*HOUR), floor(local_day(parse_date(item['early']))-origin),
                                         ceil(local_day(parse_date(item['over']))+DAY-origin)))
    appointments, issues = calendar_snapshot(data)
    if issues:
        raise ValueError('Window capacities require valid source appointments')
    grace = max([0]+[2*amount*MIN for route in (data.get('flows') or {}).values()
                     for phase, _, amount in route if phase.startswith('CP')])
    for item in appointments:
        if item['status'] == 'on-time' and not item['req'].get('executed'):
            start, latest = nominal_window(item['req'])
            stop = max(latest, item['start'])+grace+item['duration']
            movable[item['eqp']].append((floor(item['duration']), floor(start-origin), ceil(stop-origin)))
    return movable


def _window_caps(data, origin, horizon, machines, device_caps, step):
    _, _, fixed, _ = _calendar(data, origin, keep_accepted_borrows=True)
    movable = _movable_windows(data, origin)
    slots = [_free_spans(fixed.get(machine['id'], ()), origin, horizon) for machine in machines]
    cuts = tuple(range(step, horizon, step))
    windows = sorted({(0, end) for end in cuts} | {(begin, horizon) for begin in cuts}
                     | set(zip((0, *cuts), (*cuts, horizon))))
    for a, b in windows:
        capacity = []
        for m, machine in enumerate(machines):
            fixed_open = sum(max(0, min(b, end)-max(a, start)) for start, end in slots[m])
            occupied = sum(_forced(p, r, d, a, b) for p, r, d in movable[machine['id']])
            capacity.append(max(0, min(device_caps[m], fixed_open-occupied)))
        yield a, b, capacity


def _add_johnson(matrix, prepared, source, owners):
    _, _, horizon, machines, slots, lots, observations, _ = source
    names = prepared.record['typeOrder']
    type_codes = {name: i for i, name in enumerate(names)}
    initial = {prepared.machines[m]: recipe for recipe, mask in prepared.carried.items() for m in _indices(mask)}
    operation_types = {key: {names[prepared.machine_types[m]] for m in _indices(row.candidates)} if row.duration else set()
                       for key, row in observations.items()}
    bounds = saturated_flowshop_bounds(dict(machines=machines, lots=lots), initial, floor,
                                       operation_types=operation_types)
    for bound in bounds:
        first_owner = owners[bound.first_recipe, type_codes[bound.first_machine_type]]
        second_owner = owners[bound.second_recipe, type_codes[bound.second_machine_type]]
        first_rows = [observations[job.first] for job in bound.jobs]
        second_rows = [observations[job.second] for job in bound.jobs]
        terms = []
        first_begin, second_end = {}, {}
        for name, side, rows, operation_times in (('first', first_owner, first_rows, first_begin),
                                                   ('second', second_owner, second_rows, second_end)):
            for machine, variable in side:
                if any(not task.candidates & (1 << machine) for task in rows):
                    matrix.add(((variable, 1),), 'johnson-ineligible-owner', upper=0)
                    continue
                if name == 'first':
                    time = min(_forward(slots[machine], task.release, task.duration, horizon)-task.duration for task in rows)
                else:
                    time = max(_backward(slots[machine], task.deadline, task.duration)+task.duration for task in rows)
                terms.append((variable, time if name == 'first' else -time))
                operation_times[machine] = time, variable
        matrix.add(terms, 'johnson-span', upper=-bound.minimum_span)
        # On one physical device distinct saturated recipes use successive blocks.
        single_device = sum(task.duration for task in (*first_rows, *second_rows))+RECIPE_PREP
        for m in sorted(first_begin.keys() & second_end.keys()):
            a, left = first_begin[m]
            b, right = second_end[m]
            if b-a < single_device:
                matrix.add(((left, 1), (right, 1)), 'johnson-same-device-span', upper=1)
    return dict(johnsonCohorts=len(bounds), largestJohnsonSpanMs=max((item.minimum_span for item in bounds), default=0))


def _add_typed_card_cover(matrix, data, prepared, leaf, machine_load, card_load):
    names = prepared.record['typeOrder']
    _, _, (requirements, costs) = _card_components(data, names, typed=True)
    quantum = gcd(*costs.values()) or 1
    lower = {}
    added = 0
    for kind, name in enumerate(names):
        selected = {recipe for recipe, mask in leaf.items() if mask & (1 << kind)}
        lower[name] = minimum_card_mount(requirements[kind], costs, selected)
        if not lower[name]:
            continue
        terms = []
        for machine, device in enumerate(prepared.machine_types):
            if device != kind or machine not in machine_load:
                continue
            terms.extend(card_load[machine])
            if cap := prepared.capacities[machine]//quantum:
                extra = matrix.variable(cap, f'extra_card{added}')
                added += 1
                terms.append((extra, quantum))
                machine_load[machine].append((extra, quantum))
        # Actual type mounting can exceed the per-device component terms. Represent
        # only that residual, so all mounting uses physical capacity exactly once.
        matrix.add(terms, 'type-card-lower-bound', lower=lower[name])
    return dict(typedCardMountLowerMs=lower, residualCardVariables=added)


def build_profile_device_matrix(data, *, threshold, regions, selector, johnson=False, window_days=0,
                                typed_card_cover=False):
    """Return the same integer sparse matrix for both floating-point backends."""
    if type(window_days) is not int or window_days < 0:
        raise ValueError('Window length must be a nonnegative integer number of days')
    prepared = _prepare(data, threshold, regions, True, use_joint_profiles=True, use_anchor_idle=True)
    prepared = _fix_joint_profile(prepared, selector)
    leaf = dict(zip(selector['recipeOrder'], selector['typeMasks']))
    equipment_mask = {recipe: sum(1 << m for m, kind in enumerate(prepared.machine_types) if (1 << kind) & type_mask)
                      for recipe, type_mask in leaf.items()}
    source = _observations(data, prepared, leaf) if johnson or window_days else None
    if window_days:
        demand = Counter((item.recipe, item.candidates, item.duration, item.release, item.deadline)
                         for item in source[6].values())
        demands = [_Demand(recipe, eligible, duration, quantity, r, d)
                   for (recipe, eligible, duration, r, d), quantity in sorted(demand.items())]
    else:
        demands = [_Demand(row.recipe, row.eligible & equipment_mask[row.recipe], row.duration, row.quantity)
                   for row in prepared.demands]
    matrix = _IntegerMatrix()
    if source and source[-1]:
        matrix.add((), 'source-route-window-empty', lower=1)
    assigned, machine_load, process = defaultdict(list), defaultdict(list), []
    for index, row in enumerate(demands):
        candidates = []
        for machine in _indices(row.candidates):
            variable = matrix.variable(row.quantity, f'x{index}_{machine}')
            candidates.append((variable, 1))
            assigned[row.recipe, machine].append((variable, row.quantity))
            machine_load[machine].append((variable, row.duration))
            process.append((machine, variable, row))
        matrix.add(candidates, 'demand-conservation', lower=row.quantity, upper=row.quantity)
    active = {}
    owners = defaultdict(list)
    for key, terms in sorted(assigned.items()):
        recipe, machine = key
        owner = matrix.variable(1, f'y{len(active)}', binary=True)
        active[key] = owner
        owners[recipe, prepared.machine_types[machine]].append((machine, owner))
        matrix.add([(index, 1) for index, _ in terms]+[(owner, -1)], 'owner-actual-use', lower=0)
        for variable, quantity in terms:
            matrix.add(((variable, 1), (owner, -quantity)), 'allocation-needs-owner', upper=0)
        if not prepared.carried.get(recipe, 0) & (1 << machine):
            machine_load[machine].append((owner, RECIPE_PREP))
    new = 0
    for recipe, selected in sorted(leaf.items()):
        for kind in _indices(selected):
            devices = owners[recipe, kind]
            old_type = any(device_kind == kind and prepared.carried.get(recipe, 0) & (1 << m)
                           for m, device_kind in enumerate(prepared.machine_types))
            if not old_type:
                new += 1
            matrix.add(((owner, 1) for _, owner in devices), 'required-type-owner', lower=1,
                       upper=None if old_type else 1)
    if new != threshold:
        raise ValueError('The selected joint profile no longer exhausts the proved type count')
    card_columns = 0
    card_load = defaultdict(list)
    for machine, duration, members in prepared.mounts:
        picks = [active[recipe, machine] for recipe in members if (recipe, machine) in active]
        if not picks:
            continue
        observed = picks[0]
        if len(picks) > 1:
            observed = matrix.variable(1, f'card{card_columns}', binary=True)
            card_columns += 1
            for variable in picks:
                matrix.add(((variable, 1), (observed, -1)), 'mount-component-activation', upper=0)
            matrix.add([(observed, 1)]+[(variable, -1) for variable in picks], 'mount-component-exact', upper=0)
        machine_load[machine].append((observed, duration))
        card_load[machine].append((observed, duration))
    typed_card = (_add_typed_card_cover(matrix, data, prepared, leaf, machine_load, card_load)
                  if typed_card_cover else {})
    anchor_count = 0
    for machine, recipe, duration in prepared.anchor_idle:
        if (recipe, machine) in active:
            anchor_count += 1
            machine_load[machine].append((active[recipe, machine], duration))
    for machine, terms in sorted(machine_load.items()):
        matrix.add(terms, 'device-month-capacity', upper=prepared.capacities[machine])
    window_count = 0
    if window_days:
        normalized, start, horizon, machines, *_ = source
        for a, b, capacity in _window_caps(normalized, start, horizon, machines, prepared.capacities, window_days*DAY):
            window_count += 1
            window_load = defaultdict(list)
            possible = Counter()
            for machine, variable, row in process:
                duration = _forced(row.duration, row.release, row.deadline, a, b)
                if duration:
                    window_load[machine].append((variable, duration))
                    possible[machine] += duration*row.quantity
            for machine, terms in sorted(window_load.items()):
                if possible[machine] > capacity[machine]:
                    matrix.add(terms, 'device-window-capacity', upper=capacity[machine])
    span = (_add_johnson(matrix, prepared, source, owners) if johnson
            else dict(johnsonCohorts=0, largestJohnsonSpanMs=0))
    metadata = {key: prepared.record[key] for key in ('scope', 'inputSha256', 'threshold', 'regions',
                                                     'jointTableSha256', 'fixedJointProfile',
                                                     'fixedJointProfileIndex', 'requiredMonthlyWafers')}
    metadata.update(method=METHOD, demandGroups=len(demands), assignedOperations=sum(row.quantity for row in demands),
                    assignmentVariables=len(process), activeDeviceTerms=len(active), anchorIdleTerms=anchor_count,
                    johnson=johnson, windowDays=window_days, calendarWindows=window_count,
                    typedCardCover=typed_card_cover, **typed_card, **span, **matrix.summary())
    return matrix, metadata


def _rebuild_reported_matrix(data, report):
    matrix, metadata = build_profile_device_matrix(data, threshold=report['threshold'], regions=report['regions'],
                                                   selector=report['fixedJointProfile'], johnson=report['johnson'],
                                                   window_days=report['windowDays'],
                                                   typed_card_cover=report.get('typedCardCover', False))
    if any(report.get(key) != metadata[key] for key in ('inputSha256', 'jointTableSha256', 'matrixSha256')):
        raise ValueError('MILP report was built on a different source matrix')
    return matrix, metadata


def replay_profile_device_witness(data, report):
    matrix, _ = _rebuild_reported_matrix(data, report)
    return matrix.verify(report['nonzeroIntegerVariables'])


def solve_profile_device_milp(data, *, threshold, regions, selector, engine, wall_seconds=60, johnson=False,
                              window_days=0, typed_card_cover=False, build_only=False, progress=None):
    if engine not in ENGINES or not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Choose SCIP or CBC and a finite positive total wall budget')
    started = monotonic()
    matrix, metadata = build_profile_device_matrix(data, threshold=threshold, regions=regions, selector=selector,
                                                   johnson=johnson, window_days=window_days,
                                                   typed_card_cover=typed_card_cover)
    result = metadata | dict(engine=engine, wallBudgetSeconds=wall_seconds, matrixBuildSeconds=monotonic()-started,
                             status='MATRIX_BUILT', decisionScope='necessary-relaxation-within-fixed-profile')
    if progress:
        progress(result.copy())
    if build_only:
        return result
    if monotonic()-started >= wall_seconds:
        return result | dict(status='UNKNOWN', termination='MATRIX_BUILD_TIME_LIMIT', wallSeconds=monotonic()-started)

    from ortools.linear_solver import pywraplp

    solver = pywraplp.Solver.CreateSolver(engine)
    if solver is None:
        return result | dict(status='UNAVAILABLE', wallSeconds=monotonic()-started)
    result['solverVersion'] = solver.SolverVersion()
    result['singleThreadRequested'] = solver.SetNumThreads(1)
    native_build = monotonic()
    variables = [solver.BoolVar(name) if binary else solver.IntVar(0, limit, name)
                 for limit, name, binary in matrix.variables]
    bound = solver.infinity()
    for spec in matrix.rows:
        row = solver.RowConstraint(-bound if spec.lower is None else spec.lower,
                                   bound if spec.upper is None else spec.upper, '')
        for index, coefficient in spec.terms:
            row.SetCoefficient(variables[index], coefficient)
    result['nativeModelBuildSeconds'] = monotonic()-native_build
    if progress:
        progress(result | {'status': 'READY_TO_SOLVE'})
    remaining = wall_seconds-(monotonic()-started)
    if remaining <= 0:
        return result | dict(status='UNKNOWN', termination='NATIVE_BUILD_TIME_LIMIT', wallSeconds=monotonic()-started)
    solver.SetTimeLimit(max(1, floor(remaining*1000)))
    native_started = monotonic()
    code = solver.Solve()
    statuses = {getattr(solver, label): label for label in ('OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNBOUNDED',
                                                          'ABNORMAL', 'MODEL_INVALID', 'NOT_SOLVED')
                if hasattr(solver, label)}
    label = statuses.get(code, f'STATUS_{code}')
    result.update(nativeStatus=label, nativeSolveSeconds=monotonic()-native_started,
                  nativeNodes=solver.nodes(), nativeIterations=solver.iterations())
    if label == 'INFEASIBLE':
        result.update(status='INFEASIBLE_REPLAY_REQUIRED', independentIntegerReplayRequired=True)
    elif label in ('OPTIMAL', 'FEASIBLE'):
        values = [var.solution_value() for var in variables]
        if any(not isfinite(value) or abs(value-round(value)) > 1e-6 for value in values):
            result.update(status='WITNESS_REJECTED', witnessIssue='A reported variable is not integer')
        else:
            sparse = [[index, round(value)] for index, value in enumerate(values) if round(value)]
            try:
                replay = matrix.verify(sparse)
            except ValueError as error:
                result.update(status='WITNESS_REJECTED', witnessIssue=str(error))
            else:
                result.update(status='FEASIBLE_RELAXATION', integerWitnessReplay=replay,
                              nonzeroIntegerVariables=sparse)
    else:
        result['status'] = 'UNKNOWN'
    result['wallSeconds'] = monotonic()-started
    return result


def replay_profile_device_infeasibility(data, report, *, wall_seconds=60, build_only=False, progress=None):
    """Replay a floating infeasible candidate with CP-SAT on the same integer matrix."""
    if (report.get('status') != 'INFEASIBLE_REPLAY_REQUIRED' or report.get('nativeStatus') != 'INFEASIBLE'
            or report.get('engine') not in ENGINES):
        raise ValueError('Integer replay requires a floating infeasibility candidate')
    if not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Use a finite positive replay budget')
    started = monotonic()
    matrix, metadata = _rebuild_reported_matrix(data, report)
    result = metadata | dict(engine='CP-SAT', floatingEngine=report['engine'], status='MATRIX_BUILT',
                             wallBudgetSeconds=wall_seconds, matrixBuildSeconds=monotonic()-started)
    if progress:
        progress(result.copy())
    if build_only:
        return result

    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    variables = [model.new_bool_var(name) if binary else model.new_int_var(0, cap, name)
                 for cap, name, binary in matrix.variables]
    for row in matrix.rows:
        floor_bound = sum(min(0, coefficient*matrix.variables[i][0]) for i, coefficient in row.terms)
        ceil_bound = sum(max(0, coefficient*matrix.variables[i][0]) for i, coefficient in row.terms)
        lower = floor_bound if row.lower is None else max(row.lower, floor_bound)
        upper = ceil_bound if row.upper is None else min(row.upper, ceil_bound)
        if lower > upper:
            model.add(False)
        else:
            model.add_linear_constraint(sum(variables[i]*coefficient for i, coefficient in row.terms), lower, upper)
    invalid = model.validate()
    if invalid:
        raise ValueError(invalid)
    if progress:
        progress(result | {'status': 'READY_TO_SOLVE'})
    remaining = wall_seconds-(monotonic()-started)
    if remaining <= 0:
        return result | dict(status='UNKNOWN', termination='NATIVE_BUILD_TIME_LIMIT', wallSeconds=monotonic()-started)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = remaining
    native = solver.solve(model)
    result.update(nativeStatus=solver.status_name(native), solverResponse=solver.response_stats(),
                  wallSeconds=monotonic()-started)
    if native == cp_model.INFEASIBLE:
        result.update(status='INFEASIBLE_IN_INTEGER_REPLAY', profileExcluded=True)
    elif native in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        sparse = [[i, solver.value(var)] for i, var in enumerate(variables) if solver.value(var)]
        result.update(status='FEASIBLE_RELAXATION', integerWitnessReplay=matrix.verify(sparse),
                      nonzeroIntegerVariables=sparse)
    else:
        result['status'] = 'UNKNOWN'
    return result
