"""Rebuild necessary CP domains and carried-state idle on a saturated profile."""

from collections import Counter, defaultdict

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _indices, _machine_masks, _machines, _required_work
from exact_grid_device_capacity import grid_device_capacity_certificate
from exact_ordinary_time_grid import _duration
from exact_profile_anchor_certificate import EXCLUDED, OPEN, joint_profile_anchor_certificate
from exact_profile_cohort_loss import cohort_capacity_losses
from exact_profile_domain_capacity import RequiredCp, tighten_profile_capacity
from exact_profile_owner_separation import (separate_recipe_owners, separate_some_recipe_owners,
                                            separated_component_charge)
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


def _region_budget(profile, clock_capacity, machine_groups, idle, extra_mounts):
    quantum = clock_capacity['chargedWorkQuantumMs']
    regions = []
    for row in profile['regions']:
        kinds = row['types']
        # Charge only a whole-quantum subset of each proved idle window, on
        # whichever device actually carries that state. Distinct carried states
        # are disjoint. Processing, recipe and card preparation are also integral.
        integral_idle = sum(value // quantum * quantum for (kind, _), value in idle.items() if kind in kinds)
        available = sum(clock_capacity['types'][kind]['chargedCapacityUpperMs'] for kind in kinds)
        mask = sum(machine_groups[kind] for kind in kinds)
        fees = row['newRecipePreparationMs'] + row['cardComponentMountMs'] + integral_idle + extra_mounts.get(mask, 0)
        regions.append((mask, available, fees))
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


def _charge_owner_regions(kind, additional_typed, profile, machine_groups, residuals, deductions, quantum):
    evidence = []
    for region in profile['regions']:
        if kind not in region['types']:
            continue
        mask = sum(machine_groups[name] for name in region['types'])
        baseline = region['cardComponentMountMs']
        raised = max(baseline, region['typedCardMountMs'] + additional_typed)
        extra = (raised-baseline) // quantum * quantum
        remaining = deductions.get(mask, {}).get('remainingMs', residuals[mask])
        evidence.append(dict(machineMask=mask, types=region['types'], remainingBeforeMs=remaining,
                             previousCardMountLowerMs=baseline, extraMountMs=extra, remainingMs=remaining-extra))
    return evidence, next((row for row in evidence if row['remainingMs'] < 0), None)


def _owner_separation_record(rule, routes, typed_cards, prepared, profile, selected, jobs, domains,
                             earliest, calendar, machine_groups, idle, fixed, movable, residuals, deductions):
    kind, first, second, carried = rule
    type_index = prepared.record['typeOrder'].index(kind)
    required = {recipe for recipe, mask in selected.items() if mask & (1 << type_index)}
    if not {first, second, carried} <= required:
        return None, None
    requirements, costs = typed_cards
    charge = separated_component_charge(requirements[type_index], costs, required, first, second)
    if charge is None or charge['extraTypedMountMs'] <= 0:
        return None, None
    machine_type = machine_groups[kind]
    quantum = calendar['chargedWorkQuantumMs']
    proof = separate_recipe_owners(
        rule, routes=routes, jobs=jobs, domains=domains, earliest=earliest, machine_type=machine_type,
        recipe_carriers=prepared.carried, idle=idle.get((kind, carried), 0), regional_slack=residuals[machine_type],
        fixed=fixed, movable=movable, origin=calendar['originMs'], device_names=prepared.machines, quantum=quantum)
    if proof is None:
        return None, None
    evidence, over = _charge_owner_regions(kind, charge['extraTypedMountMs'], profile, machine_groups,
                                           residuals, deductions, quantum)
    conflict = (dict(reason='distinct-recipe-owner-card-capacity', machineMask=over['machineMask'],
                     remainingMs=over['remainingMs']) if over else None)
    return dict(separation=proof, mountCharge=charge, regions=evidence), conflict


def _owner_chain_record(rule, routes, typed_cards, prior, prepared, profile, selected, jobs, domains,
                        earliest, calendar, machine_groups, idle, fixed, movable, residuals, deductions):
    kind, first, second, third, fourth, carried = rule
    type_index = prepared.record['typeOrder'].index(kind)
    required = {recipe for recipe, mask in selected.items() if mask & (1 << type_index)}
    if not {first, second, third, fourth, carried} <= required:
        return None, None
    requirements, costs = typed_cards
    components = [separated_component_charge(requirements[type_index], costs, required, *pair)
                  for pair in ((first, second), (third, fourth))]
    if any(component is None or component['extraTypedMountMs'] <= 0 for component in components):
        return None, None
    machine_type = machine_groups[kind]
    quantum = calendar['chargedWorkQuantumMs']
    proof = separate_some_recipe_owners(
        rule, routes=routes, jobs=jobs, domains=domains, earliest=earliest, machine_type=machine_type,
        recipe_carriers=prepared.carried, idle=idle.get((kind, carried), 0), regional_slack=residuals[machine_type],
        fixed=fixed, movable=movable, origin=calendar['originMs'], device_names=prepared.machines, quantum=quantum)
    if proof is None:
        return None, None
    minimum = min(component['extraTypedMountMs'] for component in components)
    combined = prior['mountCharge']['extraTypedMountMs'] + minimum
    evidence, over = _charge_owner_regions(kind, combined, profile, machine_groups, residuals, deductions, quantum)
    conflict = (dict(reason='ordered-recipe-chain-card-capacity', machineMask=over['machineMask'],
                     remainingMs=over['remainingMs']) if over else None)
    return dict(separation=proof, alternativeMountCharges=components, additionalTypedMountMs=minimum,
                combinedTypedMountMs=combined, regions=evidence), conflict


def _replay_profile(data, prepared, base, profile, jobs, calendar, state, cohort_losses, owner_separation, owner_chain,
                    extra_mounts=None, start_domains=None):
    from exact_profile_route_prefix import profile_route_earliest

    owner_capacity, cards, states, fixed, movable, device_types, machine_groups = state
    target = profile['fixedJointProfile']
    selected = dict(zip(target['recipeOrder'], target['typeMasks'], strict=True))
    kinds = prepared.record['typeOrder']
    typed = tuple(machine_groups[kind] for kind in kinds)
    assignments = {recipe: sum(typed[index] for index in _indices(mask)) for recipe, mask in selected.items()}
    initial = {key: job.eligible & assignments[job.recipe] for key, job in jobs.items()}
    domains = (initial if start_domains is None else start_domains).copy()
    idle = _initial_idle(base, profile, selected, kinds)
    history = []
    conflict = None
    while True:
        before = _mask_digest(domains)
        regions = _region_budget(profile, calendar, machine_groups, idle, extra_mounts or {})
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
            residuals = {row['machineMask']: row['remainingMs'] for row in steps[-1]['regions']}
            deductions = {}
            if cohort_losses:
                origin = calendar['originMs']
                relative = {key: {machine: start-origin for machine, start in choices.items()}
                            for key, choices in earliest.items()}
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
            if not conflict and owner_separation is not None:
                proof, conflict = _owner_separation_record(
                    *owner_separation, prepared, profile, selected, jobs, domains, earliest, calendar,
                    machine_groups, idle, fixed, movable, residuals, deductions)
                if proof:
                    report['ownerSeparation'] = proof
                    if not conflict and owner_chain is not None:
                        _, routes, typed_cards = owner_separation
                        chain, conflict = _owner_chain_record(owner_chain, routes, typed_cards, proof, prepared,
                                                              profile, selected, jobs, domains, earliest, calendar,
                                                              machine_groups, idle, fixed, movable, residuals, deductions)
                        if chain:
                            report['orderedOwnerChain'] = chain
            break
        idle, domains = after_idle, after_calendar
    return dict(profileIndex=profile['profileIndex'], fixedJointProfile=target, profileSha256=profile['profileSha256'],
                outcome=EXCLUDED if conflict else OPEN, reason=conflict, iterations=history,
                initialDomainSha256=_mask_digest(initial), finalDomainSha256=_mask_digest(domains),
                tightenedOperations=sum(mask != initial[key] for key, mask in domains.items())), domains


def _propagate_owner_mounts(data, prepared, base, profile, jobs, calendar, state, cohort_losses, record, domains):
    latest = record['iterations'][-1]
    proof = latest.get('orderedOwnerChain') or latest.get('ownerSeparation')
    extra_mounts = {row['machineMask']: row['extraMountMs'] for row in proof['regions']} if proof else {}
    if not any(extra_mounts.values()):
        return record, domains
    # Feed only mandatory physical preparation. Cohort losses overlap with
    # optional lot processing and cannot be treated as operational idle.
    strengthened, refined = _replay_profile(data, prepared, base, profile, jobs, calendar, state,
                                            cohort_losses, None, None, extra_mounts=extra_mounts, start_domains=domains)
    result = dict(record, ownerMountPropagation=dict(previousFinalDomainSha256=record['finalDomainSha256'],
                  extraMountsMs=[[mask, charge] for mask, charge in sorted(extra_mounts.items())],
                  iterations=strengthened['iterations'], outcome=strengthened['outcome'], reason=strengthened['reason']))
    if strengthened['outcome'] == EXCLUDED:
        result.update(outcome=EXCLUDED, reason=dict(reason='physical-owner-mount-propagation',
                                                   conflict=strengthened['reason']))
    result.update(finalDomainSha256=strengthened['finalDomainSha256'],
                  tightenedOperations=strengthened['tightenedOperations'])
    return result, refined


def joint_profile_calendar_certificate(data, *, threshold, regions, prefix_idle_anchor=None, include_domains=False,
                                       cohort_losses=False, owner_separation=None, owner_chain=None,
                                       propagate_owner_mounts=False):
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
    owner_context = None
    if propagate_owner_mounts and owner_separation is None:
        raise ValueError('Mandatory mount propagation requires a physical owner separation proof')
    if owner_chain is not None:
        kind, *recipes, carried = owner_chain
        if (not owner_separation or kind != owner_separation[0] or len(recipes) != 4
                or len(set(recipes+[carried])) != 5 or set(recipes) & set(owner_separation[1:3])
                or not set(recipes+[carried]) <= prepared.supported.keys()):
            raise ValueError('The ordered owner chain requires two new disjoint pairs and a carried recipe')
    if owner_separation is not None:
        from exact_profile_anchor_certificate import _card_components
        from exact_profile_route_prefix import _source_routes

        kind, first, second, carried = owner_separation
        names = prepared.record['typeOrder']
        if (kind not in names or [kind] not in base['regions'] or len({first, second, carried}) != 3
                or not {first, second, carried} <= prepared.supported.keys()):
            raise ValueError('Owner separation requires one singleton region and three different source recipes')
        _, _, typed = _card_components(data, names, typed=True)
        owner_context = tuple(owner_separation), tuple(_source_routes(data)), typed
    profiles = []
    for profile in base['profiles']:
        if profile['outcome'] == EXCLUDED:
            record = {key: profile[key] for key in ('profileIndex', 'fixedJointProfile', 'profileSha256', 'outcome')}
            record['inheritedEvidenceSha256'] = profile['evidenceSha256']
        else:
            record, domains = _replay_profile(data, prepared, base, profile, jobs, calendar, state, cohort_losses,
                                              owner_context, owner_chain)
            if propagate_owner_mounts and record['outcome'] == OPEN:
                record, domains = _propagate_owner_mounts(data, prepared, base, profile, jobs, calendar, state,
                                                          cohort_losses, record, domains)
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
    if owner_separation is not None:
        value['ownerSeparationRule'] = list(owner_separation)
    if owner_chain is not None:
        value['orderedOwnerChainRule'] = list(owner_chain)
    if propagate_owner_mounts:
        value['propagateOwnerMounts'] = True
    return value | {'certificateSha256': _digest(value)}


def replay_joint_profile_calendar_certificate(data, evidence):
    result = joint_profile_calendar_certificate(data, threshold=evidence['threshold'], regions=evidence['regions'],
                                                prefix_idle_anchor=evidence.get('prefixIdleAnchor'),
                                                include_domains=evidence['includeDomains'],
                                                cohort_losses=evidence.get('cohortLosses', False),
                                                owner_separation=evidence.get('ownerSeparationRule'),
                                                owner_chain=evidence.get('orderedOwnerChainRule'),
                                                propagate_owner_mounts=evidence.get('propagateOwnerMounts', False))
    if result != evidence:
        raise ValueError('The calendar propagation certificate differs from its original-input replay')
    return result
