"""Necessary capacity losses local to a region of a saturated CP profile."""

from collections import defaultdict

from exact_changeover_bound import _indices
from exact_profile_prefix_idle import maximum_prefix_idle


def _forcing_groups(operations, alternatives, machine_type, carriers, domains, earliest, jobs):
    candidates, unconditional = [], []
    for key in operations:
        possible = domains[key] & machine_type
        if not possible or possible & ~carriers:
            continue
        devices = {index: earliest[key][index] for index in _indices(possible)}
        ready = min(devices.values())
        candidates.append((ready, key, devices))
        if domains[key] == possible:
            unconditional.append((key, devices))
    for key, devices in unconditional:
        yield None, None, (key,), jobs[key].duration, devices
    for alternative, slack in alternatives:
        if alternative & machine_type or slack < 0:
            continue
        pool = sorted((item for item in candidates
                       if not domains[item[1]] & ~(alternative | machine_type)
                       and domains[item[1]] & ~alternative), reverse=True)
        cohort, volume, devices = [], 0, {}
        for _, key, ready_by_device in pool:
            cohort.append(key)
            volume += jobs[key].duration
            for index, ready in ready_by_device.items():
                devices[index] = min(devices.get(index, ready), ready)
            if volume > slack:
                yield alternative, slack, tuple(cohort), volume, devices
                break


def _device_loss(operations, device, cutoff, region, jobs, domains, earliest, fixed, appointments):
    contributing, other = [], []
    for key in operations:
        if device not in earliest[key]:
            continue
        entry = (earliest[key][device], jobs[key].duration)
        (other if domains[key] & ~region else contributing).append(entry)
    prefix = maximum_prefix_idle(fixed, appointments, contributing, cutoff)
    stop = prefix['cutoffMs']
    return dict(
        earliestForcedStartMs=cutoff, calendarFixed=[list(span) for span in fixed],
        calendarMovable=[list(span) for span in appointments],
        contributingOperationCount=len(contributing), otherOperationCount=len(other),
        otherProcessingUpperMs=sum(max(0, min(duration, stop - ready)) for ready, duration in other),
        cutoffMs=stop, fixedOccupiedMs=prefix['fixedOccupiedMs'],
        maximumMovableOccupiedMs=prefix['maximumMovableOccupiedMs'],
        availableLowerMs=prefix['availableLowerMs'],
        contributingProcessingUpperMs=prefix['pureProcessingUpperMs'],
        regionCapacityLossLowerMs=prefix['idleLowerMs'],
    )


def cohort_capacity_losses(jobs, domains, earliest, *, device_order, type_masks, carried_states,
                           fixed, appointments, regions, true_idle, quantum_ms):
    """Replay necessary regional losses on a single common physical domain.

    Jobs expose recipe and pure duration. All domains and regions are physical
    device masks in device_order. Regions map their mask to residual capacity
    after forced processing, setup, and the already debited true idle rounded
    down separately by (machine type, recipe). The caller supplies residuals
    from these very domains and supplies an optimistic start for every choice.

    Carried states map devices to (recipe, known installed card). The caller's
    saturated profile must ensure a state cannot leave and return, remount,
    or take other preparation before it serves assigned work of that recipe.
    An omitted/unknown carrier never contributes a bound for a job which
    might use it. Calendars and earliest starts are integer ms from origin.

    A positive prefix loss can include other work whose domain extends beyond
    the charged region, so it is a region-specific capacity deduction. Never
    reuse it as true idle. Only the excess over true idle for the same group
    is newly debited. Different state groups have disjoint physical carriers.
    """
    names = tuple(device_order)
    position = {name: i for i, name in enumerate(names)}
    all_devices = (1 << len(names)) - 1
    types_union = 0
    if len(position) != len(names) or type(quantum_ms) is not int or quantum_ms <= 0:
        raise ValueError('Cohort loss requires unique physical devices and a positive integer quantum')
    for devices in type_masks.values():
        if type(devices) is not int or not devices or devices & ~all_devices or devices & types_union:
            raise ValueError('Cohort loss requires disjoint physical type masks')
        types_union |= devices
    if types_union != all_devices or jobs.keys() != domains.keys() or jobs.keys() != earliest.keys():
        raise ValueError('Cohort loss requires every source CP operation and device type')
    if fixed.keys() != position.keys() or appointments.keys() - position.keys() or carried_states.keys() - position.keys():
        raise ValueError('Cohort calendars and carried states must refer to known physical devices')
    if any(type(mask) is not int or not mask or mask & ~all_devices or type(slack) is not int
           or slack % quantum_ms for mask, slack in regions.items()):
        raise ValueError('Cohort regions and residual capacity must use an integral capacity quantum')
    if any(not name or type(idle) is not int or idle < 0 or kind not in type_masks
           for (kind, name), idle in true_idle.items()):
        raise ValueError('Cohort loss requires nonnegative true idle on known types')

    by_recipe = defaultdict(list)
    starts = {}
    for key, job in sorted(jobs.items()):
        domain, clocks = domains[key], earliest[key]
        if (type(job.duration) is not int or job.duration <= 0 or job.duration % quantum_ms
                or type(domain) is not int or not domain or domain & ~all_devices):
            raise ValueError('Cohort operations require integral positive work and nonempty physical domains')
        if clocks.keys() != {names[index] for index in _indices(domain)} or any(
                type(time) is not int or time < 0 for time in clocks.values()):
            raise ValueError('Every physical candidate requires an optimistic start from the same domain')
        starts[key] = {position[name]: time for name, time in clocks.items()}
        by_recipe[job.recipe].append(key)

    carriers = defaultdict(int)
    for kind, devices in type_masks.items():
        for index in _indices(devices):
            recipe, card = carried_states.get(names[index], (None, None))
            if recipe and card:
                carriers[kind, recipe] |= 1 << index
    alternatives = tuple(sorted(regions.items()))
    rows = {}
    for region, slack in alternatives:
        rows[region] = dict(machineMask=region, remainingBeforeMs=slack, additionalLossMs=0,
                            remainingMs=slack, witnesses=[])
    for (kind, recipe), carrier_mask in sorted(carriers.items()):
        operations = by_recipe[recipe]
        proofs = _forcing_groups(operations, alternatives, type_masks[kind], carrier_mask, domains, starts, jobs)
        previous = true_idle.get((kind, recipe), 0) // quantum_ms * quantum_ms
        best = {}
        for alternative, alternative_slack, cohort, volume, per_device in proofs:
            possible = sum(1 << index for index in per_device)
            for region, _ in alternatives:
                if possible & ~region:
                    continue
                witnesses = [
                    dict(machine=names[index], **_device_loss(operations, index, ready, region, jobs, domains,
                         starts, fixed[names[index]], appointments.get(names[index], ())))
                    for index, ready in sorted(per_device.items())
                ]
                loss = min(witness['regionCapacityLossLowerMs'] for witness in witnesses)
                charge = max(previous, loss // quantum_ms * quantum_ms)
                if charge <= best.get(region, {}).get('chargedForStateMs', previous):
                    continue
                best[region] = dict(
                    machineType=kind, recipe=recipe, alternativeMachineMask=alternative,
                    alternativeRemainingMs=alternative_slack, cohort=[list(key) for key in cohort],
                    forcedCohortProcessingMs=volume, possibleCarrierMask=possible,
                    allTargetTypeCandidatesCovered=True, trueIdleAlreadyChargedMs=previous,
                    unroundedRegionLossLowerMs=loss, chargedForStateMs=charge, additionalLossMs=charge - previous,
                    devices=witnesses,
                )
        for region, witness in best.items():
            rows[region]['witnesses'].append(witness)
            rows[region]['additionalLossMs'] += witness['additionalLossMs']
            rows[region]['remainingMs'] -= witness['additionalLossMs']
    return rows
