"""Solve the extendible calendar prefix for the first two production scores."""

from dataclasses import asdict
from hashlib import sha256
from math import isfinite
from time import monotonic

from ortools.sat.python import cp_model

from exact_bake_pools import add_pooled_bake_resources
from exact_bake_sorted import add_sorted_bake_resources
from exact_calendar import add_flexible_calendars
from exact_cp_resources import add_cp_resources
from exact_lazy_cp import add_lazy_cp_resources
from exact_lot_symmetry import (add_lot_month_ordering, add_release_ordering, canonical_lot_hint, canonical_month_hint,
                                equivalent_lot_classes, release_order_classes)
from exact_monthly_cardinality import add_monthly_cardinality
from exact_partition import MONTHLY_BRANCHES, parse_branch
from exact_prefix_domain import add_prefix_routes, prefix_domain, tighten_monthly_prefix
from exact_scheduler import (Operation, _ScheduleModel, _add_cp_task, _hint_timings, _load_lots,
                             _operation_duration, _production_calendar, _solve_lazy_stage, _time_domain)
from input_rules import resolve_wip
from optimizer import overall_objective
from platforms import normalize_platforms
from scheduler import input_fingerprint, make_json_safe, pad


OBJECTIVES = ('completedWafers', 'monthlyChangeovers')


def _prefix_hint(model, routes, monthly, grid, cutoff, month_end, hint):
    if hint is None:
        return None
    _hint_timings(model, routes, monthly, grid, month_end, hint)
    for lot in hint['lots']:
        for operation, task in zip(routes.get(lot['key'], ()), lot['routeTasks']):
            if operation.step == 'QTIME1':
                continue
            start = task['blockStart'] if operation.step.startswith('CP') else task['start']
            model.add_hint(operation.present, int(grid.at(start) < cutoff))
    return dict(hint,
                cpTasks=[task for task in hint['cpTasks'] if grid.at(task['blockStart']) < cutoff],
                batches=[batch for batch in hint['batches'] if grid.at(batch['start']) < cutoff])


def _extract_prefix(ctx, routes, cp, bake, calendar, solver, grid):
    batches, membership = [], {}
    for index, record in enumerate(bake.extract(solver), 1):
        begin, heat, release, end = (grid.absolute(record[key]) for key in
                                     ('start', 'process_start', 'release', 'end'))
        batch = dict(id='B-' + pad(index), chamber=record['chamber'], eqp=record['eqp'],
                     members=record['members'], recipe=record['recipe'], start=begin,
                     processStart=heat, release=release, end=end)
        batches.append(batch)
        membership.update((tuple(member), batch) for member in record['members'])
    lots, cp_tasks = [], []
    for lot in ctx['lots']:
        tasks = []
        route = routes[lot['key']]
        for op in route:
            if op.present is not None and not solver.value(op.present):
                break
            key = op.lot_key, op.op_index
            if op.step.startswith('CP'):
                task = _add_cp_task(ctx, lot, op, cp.selected(solver, *key), solver.value, grid)
                cp_tasks.append(task)
            elif op.step == 'BAKE':
                batch = membership[key]
                task = dict(step='BAKE', recipe=op.recipe, opIndex=op.op_index, start=batch['start'],
                            end=batch['release'], resourceEnd=batch['end'], batchId=batch['id'],
                            chamber=batch['chamber'], processStart=batch['processStart'])
            else:
                task = dict(step=op.step, recipe=op.recipe, opIndex=op.op_index,
                            start=grid.absolute(solver.value(op.start)), end=grid.absolute(solver.value(op.end)))
            tasks.append(task)
        lots.append(dict(key=lot['key'], id=lot['id'], prod=lot['prod'], platform=lot['platform'], wafer=lot['wafer'],
                         release=lot['release'], routeLength=len(route), routeTasks=tasks,
                         complete=tasks[-1]['end'] if len(tasks) == len(route) else None))
    calendar.render(solver)
    return dict(lots=lots, cpTasks=cp_tasks, batches=batches, pmRecords=ctx['pmRecords'],
                borrows=ctx['borrows'], start=ctx['start'], monthEnd=ctx['monthEnd'])


def solve_prefix(data, options=None, *, wall_seconds, objective='completedWafers', hint=None, reference=None,
                 time_quantum_us=None, cp_encoding='explicit', progress=None, lazy_physical_arcs=False,
                 minimum_wafers=None, lazy_link_seconds=None, monthly_windows=False, bake_encoding='pooled',
                 partition=(), lot_symmetry=False, release_order_symmetry=False):
    """Solve a primary maximum or strict production-rank challenge on an extendible prefix."""
    started = monotonic()
    if not isfinite(wall_seconds) or wall_seconds <= 0 or objective not in OBJECTIVES:
        raise ValueError('Invalid finite prefix budget or objective')
    if cp_encoding not in ('explicit', 'lazy') or (objective == 'monthlyChangeovers' and reference is None):
        raise ValueError('The monthly CP tier requires a complete reference schedule and a supported encoding')
    bake_builders = {'pooled': add_pooled_bake_resources, 'sorted': add_sorted_bake_resources}
    if bake_encoding not in bake_builders:
        raise ValueError('Unsupported prefix BAKE encoding')
    if lazy_physical_arcs and cp_encoding != 'lazy':
        raise ValueError('Physical arcs require lazy CP encoding')
    if minimum_wafers is not None and (objective != 'completedWafers' or reference is not None
            or type(minimum_wafers) is not int or minimum_wafers < 0):
        raise ValueError('A minimum wafer target requires the primary objective without a strict reference')
    if lazy_link_seconds is not None and (cp_encoding != 'lazy' or not isfinite(lazy_link_seconds)
            or lazy_link_seconds <= 0 or (minimum_wafers is None and reference is None)):
        raise ValueError('Link guidance needs a finite round budget and an explicit proof or feasibility target')
    partition = tuple(partition)
    monthly_branches = [parse_branch(branch) for branch in partition]
    if any(decision['kind'] not in MONTHLY_BRANCHES for decision, _ in monthly_branches):
        raise ValueError('The month-prefix cover supports only complementary monthly decisions')
    if (lot_symmetry or release_order_symmetry) and any(decision['kind'] == 'lot-in-month'
                                                       for decision, _ in monthly_branches):
        raise ValueError('Lot symmetry cannot accompany a proof branch on a specific Lot')
    options = dict(options or {}, strategy='attainment', optimizationObjective='overall-mps')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    fingerprint = input_fingerprint(data)
    for supplied in (hint, reference):
        if supplied is not None and supplied.get('changeovers', {}).get('inputSha256') != fingerprint:
            raise ValueError('Prefix hint or reference does not match the frozen input fingerprint')
    ctx = _production_calendar(data, options)
    if options.get('borrowTwoWaferGrace', data.get('borrowTwoWaferGrace', False)):
        options['borrowTwoWaferGrace'] = True
    _load_lots(ctx)
    lot_classes = equivalent_lot_classes(ctx) if lot_symmetry else ()
    release_classes = release_order_classes(ctx) if release_order_symmetry else ()
    release_labels = tuple(tuple(key for bucket in group for key in bucket) for group in release_classes)
    hint = canonical_lot_hint(hint, release_labels)
    hint = canonical_month_hint(hint, lot_classes)
    grid, _ = _time_domain(ctx, time_quantum_us, hint)
    domain = prefix_domain(ctx, grid, _operation_duration)
    model = _ScheduleModel(filter_hints=True)
    routes, monthly = add_prefix_routes(model, ctx, grid, domain, Operation, _operation_duration)
    ordering_rows = add_lot_month_ordering(model, monthly, lot_classes)
    release_order_rows = add_release_ordering(model, routes, release_classes, absent_at=domain.cutoff)
    for decision, positive in monthly_branches:
        if decision['kind'] != 'lot-in-month':
            continue
        key = decision['lotKey']
        if key not in monthly:
            raise ValueError('A prefix branch refers to an unknown scoreable Lot')
        model.add(monthly[key] == int(positive))
    resource_hint = _prefix_hint(model, routes, monthly, grid, domain.cutoff, ctx['monthEnd'], hint)
    calendar = add_flexible_calendars(ctx, model, routes, grid, domain.horizon, hint)
    cp_operations = [op for route in routes.values() for op in route if op.step.startswith('CP')]
    bake_operations = [op for route in routes.values() for op in route if op.step == 'BAKE']
    if cp_encoding == 'lazy':
        cp = add_lazy_cp_resources(model, cp_operations, ctx['machines'], data, grid.at, grid.duration,
                                   grid.at(ctx['monthEnd']), hint=resource_hint,
                                   calendar_intervals=calendar.cp_intervals, lazy_uniqueness=True)
    else:
        cp = add_cp_resources(model, cp_operations, ctx['machines'], data, grid.at, grid.duration,
                              grid.at(ctx['monthEnd']), hint=resource_hint, calendar_intervals=calendar.cp_intervals)
    calendar.bind_cp(cp)
    bake = bake_builders[bake_encoding](model, bake_operations, ctx['chambers'], grid.at, grid.duration,
                                        domain.horizon, hint=resource_hint, calendar_intervals=calendar.bake_intervals)
    wafers = sum(lot['wafer'] * monthly[lot['key']] for lot in ctx['lots'])
    prefix, target = {}, None
    required_wafers = minimum_wafers
    if objective == 'completedWafers':
        expression = wafers
        if minimum_wafers is not None:
            model.add(wafers >= minimum_wafers)
        if reference is not None:
            target = int(overall_objective(reference)[0]) + 1
            model.add(wafers >= target)
            required_wafers = target
        model.maximize(expression)
    else:
        score = overall_objective(reference)
        prefix = {'completedWafers': int(score[0])}
        model.add(wafers == prefix['completedWafers'])
        required_wafers = prefix['completedWafers']
        expression = cp.monthly_changes
        target = int(-score[1]) - 1
        model.add(expression <= target)
        model.minimize(expression)
    cardinality_cuts = add_monthly_cardinality(model, ctx['lots'], monthly, required_wafers, monthly_branches)
    tightening = (tighten_monthly_prefix(model, ctx, routes, monthly, grid, required_wafers)
                  if monthly_windows else None)
    stats = dict(variableCount=len(model.proto.variables), constraintCount=len(model.proto.constraints),
                 cpOperations=len(cp_operations), bakeOperations=len(bake_operations),
                 modelSeconds=monotonic() - started - model.hint_seconds, hintSeconds=model.hint_seconds,
                 monthlyWindows=tightening, bakeEncoding=bake_encoding, bakePools=bake.pool_sizes,
                 borrowGraceModel=calendar.borrow_grace_state(),
                 lotMonthBranchCount=len(monthly_branches), monthlyWaferCardinalityCuts=cardinality_cuts,
                 lotSymmetryGroups=len(lot_classes), lotMonthOrderingRows=ordering_rows,
                 releaseOrderGroups=len(release_classes), releaseOrderRows=release_order_rows)
    if progress is not None:
        progress(dict(stats, event='model', domain=asdict(domain), modelTimeQuantumUs=grid.quantum))
    remaining = wall_seconds - (monotonic() - started)
    schedule = None
    stage = dict(status='NOT_RUN', objective=objective, value=None, bound=None, searchRounds=[])
    if remaining > 0:
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.random_seed = int(options.get('seed', 0))
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.max_presolve_iterations = 1
        solver.parameters.cp_model_probing_level = 0
        solver.parameters.symmetry_level = 0
        if cp_encoding == 'lazy':
            status, _, rounds = _solve_lazy_stage(model, solver, objective, cp, progress, True,
                                                  reference is not None or minimum_wafers is not None,
                                                  None, lazy_link_seconds, lazy_physical_arcs)
            stage['searchRounds'] = rounds
            model_hash = rounds[-1]['modelProtoSha256']
        else:
            model_hash = sha256(model.proto.SerializeToString(deterministic=True)).hexdigest()
            status = solver.solve(model)
        stage.update(status=solver.status_name(status), modelProtoSha256=model_hash, branches=solver.num_branches,
                     solverWallSeconds=solver.wall_time, budgetSeconds=remaining)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            stage.update(value=solver.value(expression),
                         bound=solver.best_objective_bound if lazy_link_seconds is None else None,
                         completedWafers=solver.value(wafers), monthlyChangeovers=solver.value(cp.monthly_changes))
            schedule = _extract_prefix(ctx, routes, cp, bake, calendar, solver, grid)
    return make_json_safe(dict(prefix=schedule, stage=stage, inputSha256=fingerprint,
                               boundScope='extendible-production-prefix-with-accepted-calendars',
                               modelTimeQuantumUs=grid.quantum, sourceTimeQuantumUs=grid.constant_quantum,
                               cutoffMs=grid.absolute(domain.cutoff), horizonMs=grid.absolute(domain.horizon),
                               domain=asdict(domain), assumedPrefix=prefix, strictTarget=target,
                               proofPartition=list(partition),
                               minimumWafers=minimum_wafers, lazyLinkRoundBudget=lazy_link_seconds,
                               cpEncoding=cp_encoding, bakeEncoding=bake_encoding, lazyPhysicalArcs=lazy_physical_arcs,
                               lotSymmetry=lot_symmetry,
                               releaseOrderSymmetry=release_order_symmetry,
                               timing=stats | dict(totalSeconds=monotonic() - started)))
