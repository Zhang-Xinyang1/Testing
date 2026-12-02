"""Necessary recipe-state segments for one saturated, source-derived CP profile."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from math import floor, isfinite
from time import monotonic

from exact_changeover_bound import _indices
from exact_profile_device_milp import _forward, _movable_windows, _observations
from exact_saturated_shared_capacity import RECIPE_PREP, _digest, _fix_joint_profile, _prepare
from exact_type_flowshop import saturated_flowshop_bounds
from scheduler import parse_date


METHOD = 'saturated-profile-recipe-state-segments'


@dataclass(frozen=True)
class _Segment:
    recipe: str
    kind: str
    carried: bool
    minimum_start: int
    maximum_start: int
    minimum_end: int
    maximum_end: int
    minimum_length: int
    forced_work_ms: int
    forced_operations: int


@dataclass(frozen=True)
class _Johnson:
    first: int
    second: int
    minimum_length: int
    route_span_ms: int
    operations: int


def _earliest_finish(pool, rows, slots, horizon):
    return min((_forward(slots[device], row.release, row.duration, horizon)
                for row in rows for device in _indices(row.candidates & pool)), default=horizon+1)


def _release_envelope(jobs, origin):
    work = 0
    latest = 0
    for release, amount in sorted(jobs.items(), reverse=True):
        work += amount
        latest = max(latest, release+work)
    return max(latest, origin+work)


def _due_envelope(jobs, setup, horizon):
    work = 0
    latest = horizon
    for due, amount in sorted(jobs.items()):
        work += amount
        latest = min(latest, due-work-setup)
    return latest


def _segment_for(recipe, kind, rows, mandatory, typed, physical, slots, release_by_device, horizon, quantum):
    forced_work = sum(row.duration for row in mandatory)
    possible = 0
    for row in rows:
        possible |= row.candidates
    if physical:
        end_at = (max(_earliest_finish(physical, (row,), slots, horizon) for row in mandatory)
                  if mandatory else _earliest_finish(physical, rows, slots, horizon))
        # This is only one retained device, with a prefix of its actual recipe interval.
        return _Segment(recipe, kind, True, 0, 0, end_at//quantum, end_at//quantum, end_at//quantum,
                        forced_work, len(mandatory)), bool(rows) and end_at <= horizon, physical & possible

    pool = typed
    if mandatory:
        by_release, by_due = Counter(), Counter()
        for row in mandatory:
            pool &= row.candidates
            by_release[row.release] += row.duration
            by_due[row.deadline] += row.duration
        start_at = min((release_by_device[m] for m in _indices(pool)), default=horizon+1)
        latest_start = _due_envelope(by_due, RECIPE_PREP, horizon)
        earliest_end = max(_release_envelope(by_release, start_at+RECIPE_PREP),
                           max(row.release+row.duration for row in mandatory))
        minimum_length = forced_work+RECIPE_PREP
    else:
        pool &= possible
        start_at = min((release_by_device[m] for m in _indices(pool)), default=horizon+1)
        latest_start = max((row.deadline-row.duration-RECIPE_PREP for row in rows), default=-1)
        earliest_end = _earliest_finish(pool, rows, slots, horizon)
        # The source-derived profile requires actual use of this recipe/type pair.
        minimum_length = min((row.duration for row in rows), default=0)+RECIPE_PREP
    end_at = max((row.deadline for row in rows if row.candidates & pool), default=-1)
    earliest_end = max(earliest_end, start_at+minimum_length)
    latest_start = min(latest_start, end_at-minimum_length)
    result = _Segment(recipe, kind, False, start_at//quantum, latest_start//quantum, earliest_end//quantum,
                      end_at//quantum, minimum_length//quantum, forced_work, len(mandatory))
    viable = bool(pool) and start_at <= latest_start and earliest_end <= end_at
    return result, viable, pool


def _span_specs(source, prepared, segment_indices, quantum, include_skipped_stages):
    _, _, _, machines, _, lots, observations, _ = source
    names = prepared.record['typeOrder']
    installed = {prepared.machines[m]: recipe for recipe, mask in prepared.carried.items() for m in _indices(mask)}
    capabilities = _type_sets(observations, prepared, names)
    named = {key: possible if observations[key].duration else set() for key, possible in capabilities.items()}
    cohorts = saturated_flowshop_bounds(dict(machines=machines, lots=lots), installed, floor,
                                        operation_types=named, include_skipped_stages=include_skipped_stages)
    specs = []
    for cohort in cohorts:
        upstream = (cohort.first_recipe, cohort.first_machine_type)
        downstream = (cohort.second_recipe, cohort.second_machine_type)
        if upstream not in segment_indices or downstream not in segment_indices:
            raise ValueError('Johnson cohort is missing its completed fixed type profile')
        # Segment start includes the recipe change before the first pure operation.
        span = cohort.minimum_span+RECIPE_PREP
        specs.append(_Johnson(segment_indices[upstream], segment_indices[downstream], span//quantum,
                              cohort.minimum_span, len(cohort.jobs)))
    return tuple(specs), sum(cohort.skipped_stages for cohort in cohorts)


def _volume_specs(observations, types, segments, quantum):
    jobs_by_recipe = defaultdict(Counter)
    for key, job in observations.items():
        if possible := types[key]:
            jobs_by_recipe[job.recipe][frozenset(possible)] += job.duration
    novel = defaultdict(dict)
    for index, segment in enumerate(segments):
        if not segment.carried:
            novel[segment.recipe][segment.kind] = index
    for recipe, by_type in sorted(novel.items()):
        for size in range(1, len(by_type)+1):
            for subset in combinations(sorted(by_type), size):
                work = sum(amount for types, amount in jobs_by_recipe[recipe].items() if types.issubset(subset))
                if not work:
                    continue
                # Each floored segment length loses less than one tick. The sum
                # is integral, even when the original source clocks may be real.
                required = (work + size*RECIPE_PREP) // quantum - size + 1
                yield dict(segments=[by_type[kind] for kind in subset], pureWorkMs=work,
                           minimumTicks=max(0, required))


def _type_sets(observations, prepared, names):
    return {key: {names[prepared.machine_types[m]] for m in _indices(row.candidates)}
            for key, row in observations.items()}


def _project_device_calendar(free, movable, horizon, quantum):
    # Round every blocked interval inward. Even after flooring a segment's
    # endpoints, projected availability loses less than one tick at its right edge.
    fixed = []
    first = 0
    for left, right in (*free, (horizon, horizon)):
        begin, end = -(-first // quantum), left // quantum
        if begin < end:
            fixed.append((begin, end))
        first = right
    possible_appointments = []
    for duration, first, last_end in movable:
        # The inner part of an appointment always contains this many whole cells.
        length = duration // quantum - 1
        if length > 0:
            possible_appointments.append((-(-first // quantum), last_end // quantum - length, length))
    return dict(fixed=fixed, movable=possible_appointments)


def build_profile_recipe_segments(data, *, threshold, regions, selector, quantum_ms=1, johnson=True,
                                  physical_owners=False, include_skipped_stages=False, coupled_work=False):
    """Rebuild a source-derived leaf and expose integer domains without native search."""
    if type(quantum_ms) is not int or quantum_ms < 1:
        raise ValueError('Segment clock quantum must be a positive integer millisecond count')
    prepared = _fix_joint_profile(_prepare(data, threshold, regions, False, use_joint_profiles=True), selector)
    names = prepared.record['typeOrder']
    leaf = dict(zip(selector['recipeOrder'], selector['typeMasks']))
    source = _observations(data, prepared, leaf)
    data, origin, horizon, machines, slots, _, observations, failed_lots = source
    type_mask = {name: sum(1 << m for m, kind in enumerate(prepared.machine_types) if kind == i)
                 for i, name in enumerate(names)}
    release_by_device = [max((max(0, floor(parse_date(row['end'])-origin)) for row in machine['wip']
                              if parse_date(row['end']) >= origin), default=0) for machine in machines]
    capacity = {name: sum(machine['available'] and machine['type'] == name for machine in machines) for name in names}
    operation_types = _type_sets(observations, prepared, names)
    eligible, forced = defaultdict(list), defaultdict(list)
    for key, poss in operation_types.items():
        row = observations[key]
        for name in poss:
            eligible[row.recipe, name].append(row)
            if len(poss) == 1:
                forced[row.recipe, name].append(row)
    segments, errors, candidate_devices = [], [], []
    if failed_lots or any(not row.candidates for row in observations.values()):
        errors.append(dict(reason='route-window-without-qualified-device', lots=failed_lots))
    for recipe, types in sorted(leaf.items()):
        for kind_index in _indices(types):
            kind = names[kind_index]
            typed = type_mask[kind]
            physical = prepared.carried.get(recipe, 0) & typed
            key = recipe, kind
            segment, viable, owners = _segment_for(recipe, kind, eligible[key], forced[key], typed, physical, slots,
                                                    release_by_device, horizon, quantum_ms)
            candidate_devices.append([machines[index]['id'] for index in _indices(owners)])
            if not viable:
                errors.append(dict(reason='empty-segment-span', recipe=recipe, type=kind))
            segments.append(segment)
    new_count = sum(not segment.carried for segment in segments)
    if new_count != threshold:
        raise ValueError('Novel recipe/type intervals no longer exhaust the certified threshold')
    segment_indices = {(segment.recipe, segment.kind): index for index, segment in enumerate(segments)}
    spans, skipped_cohorts = (_span_specs(source, prepared, segment_indices, quantum_ms, include_skipped_stages)
                             if johnson else ((), 0))
    if any(segments[row.second].maximum_end - segments[row.first].minimum_start < row.minimum_length
           for row in spans):
        errors.append(dict(reason='infeasible-johnson-span-domain'))
    type_loads = {kind: sum(segment.minimum_length for segment in segments if segment.kind == kind) for kind in names}
    for kind in names:
        if type_loads[kind] > capacity[kind]*(horizon//quantum_ms):
            errors.append(dict(reason='aggregate-segment-length-exceeds-type-capacity', type=kind))
    identity = {key: prepared.record[key] for key in ('scope', 'inputSha256', 'threshold', 'regions', 'jointTableSha256',
                                                     'fixedJointProfile', 'fixedJointProfileIndex', 'requiredMonthlyWafers')}
    report = identity | dict(method=METHOD, clockProjection='floor-both-endpoints',
                             quantumMs=quantum_ms, horizonTicks=horizon//quantum_ms, johnson=johnson,
                             machineCountByType=capacity, minimumSegmentTicksByType=type_loads,
                             newSegments=new_count, carriedSegments=len(segments)-new_count,
                             observedOperations=len(observations), johnsonCohorts=len(spans),
                             maximumJohnsonRouteSpanMs=max((span.route_span_ms for span in spans), default=0),
                             segments=[asdict(item) for item in segments], spans=[asdict(item) for item in spans],
                             staticInfeasibility=errors)
    if include_skipped_stages:
        report['skippedStageCohorts'] = skipped_cohorts
    if coupled_work:
        volumes = list(_volume_specs(observations, operation_types, segments, quantum_ms))
        report['coupledWork'] = volumes
        if any(sum(segments[index].maximum_end-segments[index].minimum_start for index in row['segments'])
               < row['minimumTicks'] for row in volumes):
            errors.append(dict(reason='insufficient-combined-novel-recipe-segment-capacity'))
    if physical_owners:
        movable = _movable_windows(data, origin)
        names_with_candidates = {name for owners in candidate_devices for name in owners}
        report.update(ownerCandidates=candidate_devices, deviceCalendar={
            row['id']: (_project_device_calendar(free, movable[row['id']], horizon, quantum_ms) |
                        {'availableMonthTicks': capacity // quantum_ms})
            for row, free, capacity in zip(machines, slots, prepared.capacities, strict=True)
            if row['id'] in names_with_candidates
        })
    return report | {'segmentDomainSha256': _digest(report)}


def verify_profile_segment_witness(data, report):
    rebuilt = build_profile_recipe_segments(data, threshold=report['threshold'], regions=report['regions'],
                                             selector=report['fixedJointProfile'], quantum_ms=report['quantumMs'],
                                             johnson=report['johnson'],
                                             physical_owners='ownerCandidates' in report,
                                             include_skipped_stages='skippedStageCohorts' in report,
                                             coupled_work='coupledWork' in report)
    if any(report.get(key) != rebuilt[key] for key in ('jointTableSha256', 'segmentDomainSha256', 'inputSha256')):
        raise ValueError('The interval witness refers to a different segment domain')
    return _verify_endpoints(rebuilt, report['segmentEndpoints'], report.get('segmentOwners'))


def _overlap(start, end, first, last):
    return max(0, min(end, last)-max(start, first))


def _verify_owners(report, endpoints, owners):
    if not isinstance(owners, list) or len(owners) != len(endpoints):
        raise ValueError('The witness must assign one physical owner per segment')
    used, load = defaultdict(list), Counter()
    for spec, point, candidates, owner in zip(report['segments'], endpoints, report['ownerCandidates'], owners, strict=True):
        if owner not in candidates:
            raise ValueError('The witness assigns an unqualified physical segment owner')
        start, end = point
        used[owner].append(point)
        if spec['carried']:
            continue
        calendar = report['deviceCalendar'][owner]
        load[owner] += spec['minimum_length']
        if load[owner] > calendar['availableMonthTicks']:
            raise ValueError('The physical owner has insufficient monthly calendar capacity')
        blocked = sum(_overlap(start, end, a, b) for a, b in calendar['fixed'])
        blocked += sum(min(_overlap(start, end, first, first+length), _overlap(start, end, last, last+length))
                       for first, last, length in calendar['movable'])
        if end-start-blocked < spec['minimum_length']:
            raise ValueError('The physical owner has insufficient open calendar capacity inside the segment')
    for spans in used.values():
        spans = sorted(span for span in spans if span[0] < span[1])
        if any(previous[1] > current[0] for previous, current in zip(spans, spans[1:])):
            raise ValueError('Physical segment owners overlap')
    return len(used)


def _verify_endpoints(report, endpoints, owners=None):
    specs = report['segments']
    if report['staticInfeasibility'] or len(endpoints) != len(specs):
        raise ValueError('The witness has the wrong number of feasible segments')
    events = defaultdict(Counter)
    for spec, point in zip(specs, endpoints):
        if (not isinstance(point, list) or len(point) != 2 or not all(type(tick) is int for tick in point)):
            raise ValueError('Segment endpoints must be pairs of integer clock ticks')
        start, end = point
        if (not spec['minimum_start'] <= start <= spec['maximum_start']
                or not spec['minimum_end'] <= end <= spec['maximum_end'] or end-start < spec['minimum_length']):
            raise ValueError('Segment witness violates a source time or length bound')
        events[spec['kind']][start] += 1
        events[spec['kind']][end] -= 1
    peak = {}
    for kind, times in sorted(events.items()):
        active = 0
        peak[kind] = 0
        for time in sorted(times):
            active += times[time]
            peak[kind] = max(active, peak[kind])
        if peak[kind] > report['machineCountByType'][kind]:
            raise ValueError('Segment witness exceeds the real type device count')
    for span in report['spans']:
        if endpoints[span['second']][1]-endpoints[span['first']][0] < span['minimum_length']:
            raise ValueError('Segment witness violates a Johnson span bound')
    for row in report.get('coupledWork', ()):
        if sum(endpoints[index][1]-endpoints[index][0] for index in row['segments']) < row['minimumTicks']:
            raise ValueError('The segment witness violates the combined workload of a recipe across its eligible types')
    result = dict(checkedSegments=len(specs), checkedJohnsonSpans=len(report['spans']),
                  overlapPeakByType=peak, feasibleInSegmentRelaxation=True)
    if 'coupledWork' in report:
        result['checkedCoupledWorkRows'] = len(report['coupledWork'])
    if 'ownerCandidates' in report:
        result['checkedPhysicalOwners'] = _verify_owners(report, endpoints, owners)
    return result


def _modeled_overlap(model, start, end, first, last, horizon):
    first, last = max(first, 0), min(last, horizon)
    if first >= last:
        return 0
    left, right = (model.new_int_var(0, horizon, '') for _ in range(2))
    model.add_max_equality(left, [start, first])
    model.add_min_equality(right, [end, last])
    overlap = model.new_int_var(0, last-first, '')
    model.add_max_equality(overlap, [0, right-left])
    return overlap


def _add_physical_segments(model, report, starts, durations, ends):
    calendars = report['deviceCalendar']
    occupancy, loads, choices = defaultdict(list), defaultdict(list), []
    horizon = report['horizonTicks']
    for index, candidates in enumerate(report['ownerCandidates']):
        start, duration, end = starts[index], durations[index], ends[index]
        spec = report['segments'][index]
        options = {}
        for device in candidates:
            selected = options[device] = model.new_bool_var(f'owner{index}_{device}')
            occupancy[device].append(model.new_optional_interval_var(start, duration, end, selected, ''))
            if spec['carried']:
                continue
            calendar = calendars[device]
            loads[device].append(spec['minimum_length'] * selected)
            blocked = [_modeled_overlap(model, start, end, first, last, horizon) for first, last in calendar['fixed']]
            for first, last, length in calendar['movable']:
                earliest = _modeled_overlap(model, start, end, first, first+length, horizon)
                latest = _modeled_overlap(model, start, end, last, last+length, horizon)
                minimum = model.new_int_var(0, length, '')
                model.add_min_equality(minimum, [earliest, latest])
                blocked.append(minimum)
            model.add(duration >= spec['minimum_length']+sum(blocked)).only_enforce_if(selected)
        model.add_exactly_one(options.values())
        choices.append(options)
    for device, intervals in occupancy.items():
        model.add_no_overlap(intervals)
        model.add(sum(loads[device]) <= calendars[device]['availableMonthTicks'])
    return choices


def solve_profile_recipe_segments(data, *, threshold, regions, selector, quantum_ms=1, johnson=True,
                                   physical_owners=False, include_skipped_stages=False, coupled_work=False,
                                   wall_seconds=25, build_only=False, progress=None):
    if not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('Use a finite positive wall-clock budget')
    began = monotonic()
    result = build_profile_recipe_segments(data, threshold=threshold, regions=regions, selector=selector,
                                           quantum_ms=quantum_ms, johnson=johnson, physical_owners=physical_owners,
                                           include_skipped_stages=include_skipped_stages, coupled_work=coupled_work)
    result.update(status='SOURCE_DOMAIN_BUILT', wallBudgetSeconds=wall_seconds, buildSeconds=monotonic()-began,
                  decisionScope='necessary-profile-segment-relaxation')
    if progress:
        progress(result.copy())
    if build_only:
        return result
    if result['staticInfeasibility']:
        return result | dict(status='STATIC_NECESSITY_CONTRADICTION', profileExcluded=True,
                             wallSeconds=monotonic()-began)

    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    intervals, starts, durations, ends = defaultdict(list), [], [], []
    for index, spec in enumerate(result['segments']):
        start = model.new_int_var(spec['minimum_start'], spec['maximum_start'], f's{index}')
        end = model.new_int_var(spec['minimum_end'], spec['maximum_end'], f'e{index}')
        duration = model.new_int_var(spec['minimum_length'], spec['maximum_end']-spec['minimum_start'], f'd{index}')
        intervals[spec['kind']].append(model.new_interval_var(start, duration, end, f'i{index}'))
        starts.append(start)
        durations.append(duration)
        ends.append(end)
    for kind, members in sorted(intervals.items()):
        model.add_cumulative(members, [1]*len(members), result['machineCountByType'][kind])
    for span in result['spans']:
        model.add(ends[span['second']]-starts[span['first']] >= span['minimum_length'])
    for row in result.get('coupledWork', ()):
        model.add(sum(durations[index] for index in row['segments']) >= row['minimumTicks'])
    owners = _add_physical_segments(model, result, starts, durations, ends) if physical_owners else ()
    if invalid := model.validate():
        raise ValueError(invalid)
    result.update(nativeVariables=len(model.proto.variables), nativeConstraints=len(model.proto.constraints),
                  nativeModelSha256=_digest(str(model.proto)))
    if progress:
        progress(result | {'status': 'READY_TO_SOLVE'})
    remaining = wall_seconds-(monotonic()-began)
    if remaining <= 0:
        return result | dict(status='UNKNOWN', termination='BUILD_TIME_LIMIT', wallSeconds=monotonic()-began)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = remaining
    native = solver.solve(model)
    result.update(nativeStatus=solver.status_name(native), solverResponse=solver.response_stats(),
                  wallSeconds=monotonic()-began)
    if native == cp_model.INFEASIBLE:
        result.update(status='INFEASIBLE_NECESSARY_PROFILE', profileExcluded=True)
    elif native in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        points = [[solver.value(start), solver.value(end)] for start, end in zip(starts, ends)]
        selected = [next(name for name, active in row.items() if solver.boolean_value(active)) for row in owners]
        result.update(status='FEASIBLE_SEGMENT_RELAXATION', segmentEndpoints=points,
                      segmentWitnessReplay=_verify_endpoints(result, points, selected))
        if physical_owners:
            result['segmentOwners'] = selected
    else:
        result['status'] = 'UNKNOWN'
    return result
