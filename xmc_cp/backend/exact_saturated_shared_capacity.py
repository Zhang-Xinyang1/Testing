"""Integer shared-device capacity relaxation at a proved type-introduction threshold."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from json import dumps
from math import ceil, floor, isfinite
from time import monotonic

from borrow_rules import nominal_window
from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _indices, _machine_masks, _machines, _merged, _required_work
from exact_joint_profile_identity import joint_profile_identity, require_joint_profile
from exact_upper_bound import _calendar
from exact_weighted_changeover_bound import _capacities, _carry, _components, weighted_changeover_certificate
from exact_weighted_type_cover import pareto_type_cover
from input_rules import resolve_wip
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import DAY, HOUR, MIN, calendar_snapshot, input_fingerprint, local_day, parse_date


METHOD = 'saturated-cp-shared-device-capacity'
SCOPE = 'complete-production-domain-at-full-monthly-delivery'
PROFILE_SCOPE = SCOPE + '-under-a-fixed-joint-type-profile'
RECIPE_PREP = int(REFERENCE_MINUTES * MIN)


@dataclass(frozen=True)
class _Demand:
    recipe: str
    eligible: int
    duration: int
    quantity: int


@dataclass(frozen=True)
class _Prepared:
    record: dict
    demands: tuple
    machines: tuple
    machine_types: tuple
    capacities: tuple
    carried: dict
    supported: dict
    mounts: tuple
    joint_masks: tuple
    anchor_idle: tuple


def _anchor_idle_rows(data, start, work, machines, installed, recipes_by_machine):
    _, _, fixed, _ = _calendar(data, start, keep_accepted_borrows=True)
    movable = defaultdict(list)
    for row in data.get('pm') or ():
        if not row.get('start'):
            early = local_day(parse_date(row['early']))
            over = local_day(parse_date(row['over'])) + DAY
            movable[row['eqp']].append((early, over, row['hours'] * HOUR))
    appointments, _ = calendar_snapshot(data)
    maximum_grace = max([0] + [2 * MIN * amount for route in data.get('flows', {}).values()
                               for step, _, amount in route if step.startswith('CP')])
    for appointment in appointments:
        request = appointment['req']
        if not request.get('executed') and appointment['status'] == 'on-time':
            earliest, latest = nominal_window(request)
            duration = appointment['duration']
            end = max(latest, appointment['start']) + maximum_grace + duration
            movable[appointment['eqp']].append((earliest, end, duration))
    rows = []
    for machine, active in sorted(recipes_by_machine.items()):
        anchor = installed[machine]
        recipe = anchor['recipe']
        if recipe not in active or not anchor.get('card') or anchor.get('cardInferred'):
            continue
        first = min(job.release for job in work[recipe] if job.machines & (1 << machine))
        if first <= 0:
            continue
        name = machines[machine]['id']
        occupied = _merged((max(0, floor(a-start)), min(first, ceil(b-start))) for a, b in fixed[name])
        possible_movable = sum(min(ceil(duration), max(0, min(first, ceil(b-start)) - max(0, floor(a-start))))
                               for a, b, duration in movable[name])
        unavoidable_idle = first - sum(b-a for a, b in occupied) - possible_movable
        if unavoidable_idle > 0:
            rows.append((machine, recipe, unavoidable_idle))
    return tuple(rows)


def _prepare(data, threshold, regions, card_prep, use_joint_profiles=False, use_anchor_idle=False):
    if type(threshold) is not int or threshold < 1:
        raise ValueError('The saturation threshold must be a positive integer')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    start = parse_date(data['meta']['start'])
    stop = start + data['meta']['days'] * DAY
    horizon = ceil(stop - start)
    machines, free = _machines(data, start, horizon)
    groups, eligibility = _machine_masks(data, machines)
    work, wafers = _required_work(data, start, horizon, free, groups, eligibility)
    names = tuple(sorted(groups))
    type_index = {name: index for index, name in enumerate(names)}
    machine_types = tuple(type_index[machine['type']] for machine in machines)
    devices = tuple(machine['id'] for machine in machines)
    type_caps, device_caps = _capacities(data, start, stop, conservative=False)
    caps = tuple(device_caps.get(name, 0) for name in devices)
    cover = pareto_type_cover(data, regions, through=threshold,
                             type_capacity_upper_ms={name: type_caps.get(name, 0) for name in names},
                             joint_limit=1024 if use_joint_profiles else None,
                             exact_type_introductions=threshold if use_joint_profiles else None)
    if cover['status'] != 'COMPLETE':
        raise ValueError('A complete type-mask replay is required before imposing saturation')
    regions = cover['regions']
    record = dict(method=METHOD, scope=SCOPE, inputSha256=input_fingerprint(data), threshold=threshold,
                  requiredMonthlyWafers=wafers, typeOrder=list(names), regions=regions, cardPrep=card_prep,
                  typeCapacityUpperMs=cover['typeCapacityUpperMs'], typeMaskReplay=cover['counts'])
    joint_masks = ()
    if use_joint_profiles:
        if cover['jointStatus'] != 'COMPLETE':
            raise ValueError('The requested joint type profiles did not complete with a proved saturation count')
        joint_masks = tuple(tuple(profile) for profile in cover['jointTypeMasks'])
        record.update(jointProfiles=True, jointProfileCount=len(joint_masks))
    supported = cover['supportedTypeMasks']
    if not cover['hasRelaxedCover']:
        return _Prepared(record, (), devices, machine_types, caps, {}, supported, (), joint_masks, ())
    bound = weighted_changeover_certificate(data, tuple(zip(regions, (65, 35))), through=threshold-1,
                                           card_prep=True, machine_capacity=False)
    if bound['monthlyChangeoversLowerBound'] < threshold:
        raise ValueError('The type-only bound did not prove that the threshold is saturated')
    record['typeSaturation'] = dict(through=threshold-1, thresholdProven=threshold,
                                    weights=(65, 35), weightedCapacityUpperMs=bound['weightedCapacityUpperMs'],
                                    comparison=bound['budgetComparisons'][-1])
    # Each proved new recipe/type pair consumes its own counted transition.
    # Any move to another machine with the same type would consume an extra one.
    used = 0
    for jobs in work.values():
        for job in jobs:
            used |= job.machines
    _, carried, _, _ = _carry(machines, start, used, type_index)
    installed = {m: row for m in _indices(used) for row in machines[m]['wip'] if parse_date(row['end']) >= start}
    cards = {row['recipe']: set(row['cards']) for row in data.get('recipes', ())}
    allowed_cards = dedicated_card_types(data)
    preparations = data.get('cardSetupMinutes') or {}
    if any(not isfinite(value) or value < 0 for value in preparations.values()):
        raise ValueError('Card mounting duration must be finite and nonnegative')
    demands = []
    recipes_by_machine = defaultdict(set)
    for recipe, jobs in sorted(work.items()):
        recipe_types = sum(1 << index for index, name in enumerate(names) if groups[name] & carried[recipe])
        observed = 0
        for mask in supported[recipe]:
            observed |= mask
        allowed = 0
        for m, row in installed.items():
            kind = machine_types[m]
            if not observed & (1 << kind):
                continue
            if recipe_types & (1 << kind):
                if not carried[recipe] & (1 << m):
                    continue
                mounted = row.get('card') if not row.get('cardInferred') else None
                if mounted and (mounted not in cards[recipe]
                                or not card_type_allows(allowed_cards, mounted, names[kind])):
                    continue
            allowed |= 1 << m
        grouped = Counter((job.machines & allowed, job.duration) for job in jobs)
        for (eligible, duration), quantity in sorted(grouped.items()):
            demands.append(_Demand(recipe, eligible, duration, quantity))
            for m in _indices(eligible):
                recipes_by_machine[m].add(recipe)
    mounts = []
    if card_prep:
        for m, active in sorted(recipes_by_machine.items()):
            row = installed[m]
            if not row.get('card') or row.get('cardInferred'):
                continue
            kind = names[machine_types[m]]
            choices = {recipe: {card for card in cards[recipe] if card_type_allows(allowed_cards, card, kind)}
                       for recipe in active}
            for members, possible in _components(choices, active, True):
                if row['card'] in possible:
                    continue
                minimum = min((floor(preparations.get(card, REFERENCE_MINUTES) * MIN)
                               for card in possible), default=0)
                if minimum:
                    mounts.append((m, minimum, members))
    idle = _anchor_idle_rows(data, start, work, machines, installed, recipes_by_machine) if use_anchor_idle else ()
    if use_anchor_idle:
        record.update(anchorIdle=True, anchorIdleDeviceRows=len(idle))
    return _Prepared(record, tuple(demands), devices, machine_types, caps, dict(carried), supported, tuple(mounts),
                     joint_masks, idle)


def _digest(obj):
    return sha256(dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def _joint_cover(prepared):
    return dict(inputSha256=prepared.record['inputSha256'], through=prepared.record['threshold'],
                typeOrder=prepared.record['typeOrder'], jointRecipeOrder=sorted(prepared.supported),
                jointTypeMasks=[list(row) for row in prepared.joint_masks], jointStatus='COMPLETE')


def _joint_selectors(prepared):
    cover = _joint_cover(prepared)
    context = {key: prepared.record[key] for key in ('inputSha256', 'threshold', 'regions')}
    return context | {'jointTableSha256': _digest(cover), 'profiles': [
        joint_profile_identity(cover, masks) for masks in prepared.joint_masks]}


def saturated_joint_profile_selectors(data, *, threshold, regions):
    """Return ordered selectors for separate low-memory calls to saturated_shared_capacity."""
    return _joint_selectors(_prepare(data, threshold, regions, False, use_joint_profiles=True))


def _fix_joint_profile(prepared, selector):
    cover = _joint_cover(prepared)
    masks = require_joint_profile(cover, selector)
    index = cover['jointTypeMasks'].index(masks)
    return replace(prepared, joint_masks=(tuple(masks),), record=prepared.record | {
        'scope': PROFILE_SCOPE, 'fixedJointProfile': joint_profile_identity(cover, masks),
        'fixedJointProfileIndex': index+1, 'jointTableSha256': _digest(cover), 'enforcedJointProfileCount': 1})


def verify_saturated_joint_selection(data, *, threshold, regions, selector):
    """Verify one selector against the source without loading the native solver."""
    prepared = _prepare(data, threshold, regions, False, use_joint_profiles=True)
    return _fix_joint_profile(prepared, selector).record


def _build(prepared, cp_model):
    model = cp_model.CpModel()
    rows = []
    assignments = defaultdict(list)
    machine_load = defaultdict(list)
    for index, demand in enumerate(prepared.demands):
        portions = []
        for machine in _indices(demand.eligible):
            portion = model.new_int_var(0, demand.quantity, f'work_{index}_{machine}')
            portions.append((machine, portion))
            assignments[demand.recipe, machine].append((portion, demand.quantity))
            machine_load[machine].append(demand.duration * portion)
        model.add(sum(portion for _, portion in portions) == demand.quantity)
        rows.append(portions)
    active = {}
    devices_by_recipe_type = defaultdict(list)
    for (recipe, machine), terms in sorted(assignments.items()):
        flow = sum(portion for portion, _ in terms)
        limit = sum(bound for _, bound in terms)
        is_active = model.new_bool_var(f'active_{len(active)}')
        model.add(flow >= is_active)
        model.add(flow <= limit * is_active)
        active[recipe, machine] = is_active
        devices_by_recipe_type[recipe, prepared.machine_types[machine]].append((machine, is_active))
        if not prepared.carried[recipe] & (1 << machine):
            machine_load[machine].append(RECIPE_PREP * is_active)
    introductions = []
    profiles = []
    for number, (recipe, masks) in enumerate(sorted(prepared.supported.items())):
        bits = []
        for kind in range(len(prepared.record['typeOrder'])):
            pairs = devices_by_recipe_type.get((recipe, kind))
            if not pairs:
                continue
            members = [value for _, value in pairs]
            if len(members) == 1:
                observed = members[0]
            else:
                observed = model.new_bool_var(f'type_{number}_{kind}')
                if any(prepared.carried[recipe] & (1 << machine) for machine, _ in pairs):
                    model.add_max_equality(observed, members)
                else:
                    model.add(sum(members) == observed)
            if not any(prepared.carried[recipe] & (1 << machine) for machine, _ in pairs):
                introductions.append(observed)
            bits.append((1 << kind) * observed)
        profile = model.new_int_var_from_domain(cp_model.Domain.from_values(masks), f'profile_{number}')
        model.add(profile == sum(bits))
        profiles.append(profile)
    if prepared.record.get('jointProfiles'):
        model.add_allowed_assignments(profiles, prepared.joint_masks)
    model.add(sum(introductions) == prepared.record['threshold'])
    for i, (machine, milliseconds, members) in enumerate(prepared.mounts):
        choices = [active[recipe, machine] for recipe in members]
        counted = choices[0] if len(choices) == 1 else model.new_bool_var(f'card_component_{i}')
        if len(choices) > 1:
            model.add_max_equality(counted, choices)
        machine_load[machine].append(milliseconds * counted)
    for machine, recipe, duration in prepared.anchor_idle:
        machine_load[machine].append(duration * active[recipe, machine])
    for machine, terms in sorted(machine_load.items()):
        model.add(sum(terms) <= prepared.capacities[machine])
    return model, rows


def _check(prepared, assignment):
    if len(assignment) != len(prepared.demands):
        raise ValueError('Wrong number of demand rows')
    loads = Counter()
    actives = defaultdict(set)
    indices = {name: index for index, name in enumerate(prepared.machines)}
    for demand, allocations in zip(prepared.demands, assignment):
        if not isinstance(allocations, dict):
            raise ValueError('Each demand row requires a machine-to-quantity allocation')
        count = 0
        for name, number in allocations.items():
            machine = indices.get(name)
            if (machine is None or not demand.eligible & (1 << machine) or type(number) is not int or number <= 0):
                raise ValueError('Ineligible machine or nonpositive allocation')
            count += number
            loads[machine] += demand.duration * number
            actives[demand.recipe, prepared.machine_types[machine]].add(machine)
        if count != demand.quantity:
            raise ValueError('Allocation does not conserve demand')
    masks = Counter()
    introductions = 0
    for (recipe, kind), devices in actives.items():
        masks[recipe] |= 1 << kind
        new = [machine for machine in devices if not prepared.carried[recipe] & (1 << machine)]
        if new:
            if len(devices) != 1:
                raise ValueError('A new recipe/type pair uses multiple machines')
            introductions += 1
            loads[new[0]] += RECIPE_PREP
    if introductions != prepared.record['threshold'] or any(
            masks[recipe] not in masks_for_recipe for recipe, masks_for_recipe in prepared.supported.items()):
        raise ValueError('Allocation violates the saturated type budget or a recipe type mask')
    if prepared.record.get('jointProfiles'):
        chosen = tuple(masks[recipe] for recipe in sorted(prepared.supported))
        if chosen not in prepared.joint_masks:
            raise ValueError('Allocation violates the joint type profile')
    for machine, duration, recipes in prepared.mounts:
        kind = prepared.machine_types[machine]
        if any(machine in actives.get((recipe, kind), ()) for recipe in recipes):
            loads[machine] += duration
    for machine, recipe, duration in prepared.anchor_idle:
        if machine in actives.get((recipe, prepared.machine_types[machine]), ()):
            loads[machine] += duration
    if any(load > prepared.capacities[machine] for machine, load in loads.items()):
        raise ValueError('Allocation exceeds an original device-month capacity')
    return {'introductions': introductions,
            'deviceLoadMs': {name: loads[i] for i, name in enumerate(prepared.machines)}}


def replay_saturated_assignment(data, report):
    """Rebuild the original capacities and check the integer allocation in Python."""
    prepared = _prepare(data, report['threshold'], report['regions'], report['cardPrep'],
                        report.get('jointProfiles', False), report.get('anchorIdle', False))
    if 'fixedJointProfile' in report:
        prepared = _fix_joint_profile(prepared, report['fixedJointProfile'])
    if prepared.record['inputSha256'] != report['inputSha256']:
        raise ValueError('Assignment refers to a different input')
    return _check(prepared, report['relaxedAssignment'])


def saturated_shared_capacity(data, *, threshold, regions, wall_seconds=30, card_prep=False,
                              progress=None, build_only=False, use_joint_profiles=False, use_anchor_idle=False,
                              fixed_joint_profile=None):
    """Solve a necessary condition for full delivery with one native worker.

    An allocation ignores chronology, BAKE and shared card availability.
    Its infeasibility rules out the threshold. Its feasibility is an integer
    allocation witness in the relaxation only.
    """
    from ortools.sat.python import cp_model

    if not isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError('A finite positive wall budget is required')
    started = monotonic()
    prepared = _prepare(data, threshold, regions, card_prep, use_joint_profiles or fixed_joint_profile is not None,
                        use_anchor_idle)
    if fixed_joint_profile is not None:
        prepared = _fix_joint_profile(prepared, fixed_joint_profile)
    record = prepared.record | dict(wallBudgetSeconds=wall_seconds)
    if not any(prepared.supported.values()):
        return record | dict(status='INFEASIBLE', proof='two-region-type-cover',
                             monthlyChangeoversLowerBound=threshold+1, wallSeconds=monotonic()-started)
    model, rows = _build(prepared, cp_model)
    invalid = model.validate()
    if invalid:
        raise ValueError(invalid)
    record.update(modelSha256=sha256(model.proto.SerializeToString(deterministic=True)).hexdigest(),
                  demandGroups=len(rows), assignedOperationCount=sum(row.quantity for row in prepared.demands),
                  assignmentVariables=sum(map(len, rows)), machineCardComponents=len(prepared.mounts),
                  variableCount=len(model.proto.variables), constraintCount=len(model.proto.constraints),
                  buildSeconds=monotonic()-started, status='BUILT')
    if progress:
        progress(record.copy())
    if build_only:
        return record
    remaining = wall_seconds - (monotonic()-started)
    if remaining <= 0:
        return record | dict(status='UNKNOWN', wallSeconds=monotonic()-started)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = remaining
    solver.parameters.linearization_level = 2
    status = solver.solve(model)
    record.update(status=solver.status_name(status), solverResponse=solver.response_stats(),
                  wallSeconds=monotonic()-started)
    if status == cp_model.INFEASIBLE:
        if fixed_joint_profile is None:
            record.update(proof='integer-shared-capacity-infeasible', monthlyChangeoversLowerBound=threshold+1)
        else:
            record.update(proof='integer-shared-capacity-infeasible-within-profile', profileExcluded=True)
    if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        record['relaxedAssignment'] = [{prepared.machines[i]: solver.value(var) for i, var in row
                                        if solver.value(var)} for row in rows]
        record['assignmentReplay'] = _check(prepared, record['relaxedAssignment'])
    return record
