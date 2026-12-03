"""Rebuild necessary CP domains and carried-state idle on a saturated profile."""

from collections import Counter, defaultdict

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _indices, _machine_masks, _machines, _required_work
from exact_grid_device_capacity import grid_device_capacity_certificate
from exact_ordinary_time_grid import _duration
from exact_profile_anchor_certificate import EXCLUDED, OPEN, joint_profile_anchor_certificate
from exact_profile_cohort_loss import cohort_capacity_losses
from exact_profile_domain_capacity import RequiredCp, tighten_profile_capacity
from exact_profile_prefix_idle import _CpWork, _anchor_states, _strongest_for_mask
from exact_saturated_shared_capacity import _digest, _prepare
from input_rules import resolve_wip
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import MIN


METHOD = 'saturated-grid-calendar-domain-propagation'


def _machine_groups(prepared):
    return {kind: sum(1 << idx for idx, group in enumerate(prepared.machine_types) if group == type_index)
            for type_index, kind in enumerate(prepared.record['typeOrder'])}


def _required_operations(data, prepared, machines, free, origin, horizon):
    by_type, qualifications = _machine_masks(data, machines)
    indexed = {}
    _, wafers = _required_work(data, origin, horizon, free, by_type, qualifications, operations=indexed)
    allowed_recipe = defaultdict(int)
    for row in prepared.demands:
        allowed_recipe[row.recipe] |= row.eligible
    jobs = {key: RequiredCp(recipe, row.duration, row.machines & allowed_recipe[recipe])
            for key, (recipe, row) in indexed.items()}
    reconstructed = Counter((job.recipe, job.duration, job.eligible) for job in jobs.values())
    original = Counter({(row.recipe, row.duration, row.eligible): row.quantity for row in prepared.demands})
    if reconstructed != original or wafers != prepared.record['requiredMonthlyWafers']:
        raise ValueError('Individual CP operation domains do not match the saturated recipe workload')
    return jobs


def _available_owner_work(data, machines, clock_capacity, states):
    restrictions = dedicated_card_types(data)
    setup = REFERENCE_MINUTES * MIN
    times = data.get('cardSetupMinutes') or {}
    cards_by_type = {
        (row['recipe'], kind): {card for card in row['cards'] if card_type_allows(restrictions, card, kind)}
        for row in data['recipes'] for kind in clock_capacity['types']
    }
    owner_capacity = defaultdict(list)
    for recipe in (row['recipe'] for row in data['recipes']):
        for machine in machines:
            name, kind = machine['id'], machine['type']
            legal = cards_by_type[recipe, kind]
            _, current_card, _ = states.get(name, (None, None, 0))
            mounting = (min(_duration(times.get(card, REFERENCE_MINUTES), MIN, 'Incoming card duration', allow_zero=True)
                            for card in legal) if legal and current_card and current_card not in legal else 0)
            upper = clock_capacity['devices'][name]['chargedCapacityUpperMs']
            owner_capacity[recipe].append(upper-setup-mounting if legal else -1)
    return cards_by_type, owner_capacity


def _initial_idle(base, profile, selected, machine_types):
    idle = {(row['machineType'], row['recipe']): row['minimumIdleMs']
            for row in base['anchorProvenance']
            if selected[row['recipe']] & (1 << machine_types.index(row['machineType']))}
    if evidence := base.get('prefixIdleEvidence'):
        key = evidence['machineType'], evidence['recipe']
        if key in idle:
            witness = next(row for row in evidence['maskWitnesses']
                           if row['recipeTypeMask'] == selected[evidence['recipe']])
            idle[key] = max(idle[key], witness['minimumIdleMs'])
    for region in profile['regions']:
        if sum(value for (kind, _), value in idle.items() if kind in region['types']) != region['anchoredIdleMs']:
            raise ValueError('Inherited carried-state evidence changed its regional charge')
    return idle


def _region_budget(profile, clock_capacity, machine_groups, idle):
    quantum = clock_capacity['chargedWorkQuantumMs']
    regions = []
    for row in profile['regions']:
        kinds = row['types']
        # Charge only a whole-quantum subset of each proved idle window, on
        # whichever device actually carries that state. Distinct carried states
        # are disjoint. Processing, recipe and card preparation are also integral.
        integral_idle = sum(value // quantum * quantum for (kind, _), value in idle.items() if kind in kinds)
        available = sum(clock_capacity['types'][kind]['chargedCapacityUpperMs'] for kind in kinds)
        fees = row['newRecipePreparationMs'] + row['cardComponentMountMs'] + integral_idle
        regions.append((sum(machine_groups[kind] for kind in kinds), available, fees))
    return regions


def _relative_calendars(clock_capacity):
    origin = clock_capacity['originMs']
    fixed, movable = {}, {}
    for name, row in clock_capacity['devices'].items():
        fixed[name] = [(block['startMs']-origin, block['endMs']-origin) for block in row['fixedBlockers']]
        movable[name] = [(item['earliestStartMs']-origin, item['latestStartMs']-origin, item['durationMs'])
                         for item in row['movableAppointments']]
    return fixed, movable


def _state_idle(jobs, earliest, kinds, idle, states, fixed, movable, cards, origin):
    work = defaultdict(list)
    for operation, first in earliest.items():
        recipe = jobs[operation].recipe
        work[recipe].append(_CpWork(*operation, recipe, jobs[operation].duration,
                                     {name: time-origin for name, time in first.items()}))
    revised, evidence = dict(idle), []
    for (kind, recipe), minimum in idle.items():
        witness = _strongest_for_mask(work[recipe], set(kinds.values()), kind, recipe, kinds,
                                      states, fixed, movable, cards[recipe, kind])
        if witness['minimumIdleMs'] > minimum:
            revised[kind, recipe] = witness['minimumIdleMs']
            evidence.append(dict(machineType=kind, recipe=recipe, replacedIdleMs=minimum, **witness))
    return revised, evidence


def _mask_digest(domains):
    return _digest([[lot, index, mask] for (lot, index), mask in sorted(domains.items())])


def _replay_profile(data, prepared, base, profile, jobs, calendar, state, cohort_losses):
    from exact_profile_route_prefix import profile_route_earliest

    owner_capacity, cards, states, fixed, movable, device_types, machine_groups = state
    target = profile['fixedJointProfile']
    selected = dict(zip(target['recipeOrder'], target['typeMasks'], strict=True))
    kinds = prepared.record['typeOrder']
    typed = tuple(machine_groups[kind] for kind in kinds)
    assignments = {recipe: sum(typed[index] for index in _indices(mask)) for recipe, mask in selected.items()}
    initial = {key: job.eligible & assignments[job.recipe] for key, job in jobs.items()}
    domains = initial.copy()
    idle = _initial_idle(base, profile, selected, kinds)
    history = []
    conflict = None
    while True:
        before = _mask_digest(domains)
        regions = _region_budget(profile, calendar, machine_groups, idle)
        domains, steps, conflict = tighten_profile_capacity(jobs, domains, regions, typed, prepared.carried, owner_capacity)
        report = dict(beforeDomainSha256=before, afterCapacityDomainSha256=_mask_digest(domains), capacitySteps=steps)
        history.append(report)
        if conflict:
            break
        possible = defaultdict(int)
        for key, mask in domains.items():
            possible[jobs[key].recipe] |= mask
        if missing := next(((recipe, kinds[index]) for recipe, mask in selected.items() for index in _indices(mask)
                           if not possible[recipe] & typed[index]), None):
            conflict = dict(reason='selected-recipe-type-without-operation', recipe=missing[0], machineType=missing[1])
            break
        allowed = {key: (jobs[key].duration, [prepared.machines[index] for index in _indices(mask)])
                   for key, mask in domains.items()}
        earliest = profile_route_earliest(data, calendar, allowed)
        if empty := next((key for key, candidates in earliest.items() if not candidates), None):
            conflict = dict(reason='route-operation-without-calendar-capacity', operation=list(empty))
            break
        if earliest.keys() != domains.keys():
            raise ValueError('Calendar propagation did not cover all required operations')
        device_codes = {name: index for index, name in enumerate(prepared.machines)}
        after_calendar = {key: sum(1 << device_codes[name] for name in candidates)
                          for key, candidates in earliest.items()}
        after_idle, witnesses = _state_idle(jobs, earliest, device_types, idle, states, fixed, movable, cards,
                                             calendar['originMs'])
        report.update(calendarTightenedOperations=sum(domains[key] != mask for key, mask in after_calendar.items()),
                      afterCalendarDomainSha256=_mask_digest(after_calendar), strengthenedIdle=witnesses)
        if after_idle == idle and after_calendar == domains:
            if cohort_losses:
                origin = calendar['originMs']
                relative = {key: {machine: start-origin for machine, start in choices.items()}
                            for key, choices in earliest.items()}
                residuals = {row['machineMask']: row['remainingMs'] for row in steps[-1]['regions']}
                deductions = cohort_capacity_losses(
                    jobs, domains, relative, device_order=prepared.machines, type_masks=machine_groups,
                    carried_states={name: (recipe, card) for name, (recipe, card, _) in states.items()},
                    fixed=fixed, appointments=movable, regions=residuals, true_idle=idle,
                    quantum_ms=calendar['chargedWorkQuantumMs'])
                report['regionalCohortLosses'] = list(deductions.values())
                over = next((row for row in deductions.values() if row['remainingMs'] < 0), None)
                if over is not None:
                    conflict = dict(reason='regional-carried-cohort-capacity', machineMask=over['machineMask'],
                                    remainingMs=over['remainingMs'])
            break
        idle, domains = after_idle, after_calendar
    return dict(profileIndex=profile['profileIndex'], fixedJointProfile=target, profileSha256=profile['profileSha256'],
                outcome=EXCLUDED if conflict else OPEN, reason=conflict, iterations=history,
                initialDomainSha256=_mask_digest(initial), finalDomainSha256=_mask_digest(domains),
                tightenedOperations=sum(mask != initial[key] for key, mask in domains.items())), domains


def joint_profile_calendar_certificate(data, *, threshold, regions, prefix_idle_anchor=None, include_domains=False,
                                       cohort_losses=False):
    """Propagate all original profile leaves. Evidence applies only at saturation."""
    base = joint_profile_anchor_certificate(data, threshold=threshold, regions=regions, typed_card_cover=True,
                                            prefix_idle_anchor=prefix_idle_anchor, grid_prefix=True)
    prepared = _prepare(data, threshold, regions, False, use_joint_profiles=True)
    calendar = grid_device_capacity_certificate(data)
    origin = calendar['originMs']
    horizon = calendar['monthEndMs'] - origin
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    machines, free = _machines(data, origin, horizon)
    if tuple(machine['id'] for machine in machines) != prepared.machines:
        raise ValueError('The fixed device order did not replay')
    jobs = _required_operations(data, prepared, machines, free, origin, horizon)
    states = _anchor_states(machines, origin)
    cards, owner_capacity = _available_owner_work(data, machines, calendar, states)
    fixed, movable = _relative_calendars(calendar)
    device_types = {machine['id']: machine['type'] for machine in machines}
    state = owner_capacity, cards, states, fixed, movable, device_types, _machine_groups(prepared)
    profiles = []
    for profile in base['profiles']:
        if profile['outcome'] == EXCLUDED:
            record = {key: profile[key] for key in ('profileIndex', 'fixedJointProfile', 'profileSha256', 'outcome')}
            record['inheritedEvidenceSha256'] = profile['evidenceSha256']
        else:
            record, domains = _replay_profile(data, prepared, base, profile, jobs, calendar, state, cohort_losses)
            if include_domains and record['outcome'] == OPEN:
                record['operationMachineDomains'] = [[lot, index, [prepared.machines[i] for i in _indices(mask)]]
                                                     for (lot, index), mask in sorted(domains.items())]
        profiles.append(record | {'evidenceSha256': _digest(record)})
    value = {key: base[key] for key in ('inputSha256', 'threshold', 'regions', 'scope', 'completeMonthlyWafers',
                                        'jointTableSha256', 'profileCount', 'prefixIdleAnchor') if key in base}
    value.update(method=METHOD, baseCertificateSha256=base['certificateSha256'],
                 lastMonthlyFinishMs=calendar['lastMonthlyFinishMs'], chargedWorkQuantumMs=calendar['chargedWorkQuantumMs'],
                 deviceCapacitySha256=_digest(calendar), excludedProfileCount=sum(r['outcome'] == EXCLUDED for r in profiles),
                 includeDomains=include_domains, profiles=profiles)
    if cohort_losses:
        value['cohortLosses'] = True
    return value | {'certificateSha256': _digest(value)}


def replay_joint_profile_calendar_certificate(data, evidence):
    result = joint_profile_calendar_certificate(data, threshold=evidence['threshold'], regions=evidence['regions'],
                                                prefix_idle_anchor=evidence.get('prefixIdleAnchor'),
                                                include_domains=evidence['includeDomains'],
                                                cohort_losses=evidence.get('cohortLosses', False))
    if result != evidence:
        raise ValueError('The calendar propagation certificate differs from its original-input replay')
    return result
