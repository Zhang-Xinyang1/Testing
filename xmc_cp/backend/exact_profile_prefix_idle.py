"""Integer unavoidable-idle checks before a carried CP recipe has departed."""

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _merged
from exact_full_delivery_time_bound import integer_timestamp
from exact_saturated_shared_capacity import _digest
from exact_upper_bound import _calendar, _availability
from input_rules import flow_product, resolve_wip, row_key
from platforms import card_type_allows, clean_type, dedicated_card_types, normalize_platforms
from scheduler import HOUR, MIN, _parse_route, gap, groups, input_fingerprint


@dataclass(frozen=True)
class _CpWork:
    lot_key: str
    op_index: int
    recipe: str
    duration: int
    first_by_machine: dict


def _overlap(span, stop):
    left, right = span
    return max(0, min(stop, right) - max(0, left))


def _prefix_at(fixed, movable, supply, stop):
    reserved = sum(_overlap(span, stop) for span in fixed)
    possible_movable = sum(_overlap(span, stop) for span in movable)
    pure = sum(max(0, min(duration, stop - ready)) for ready, duration in supply)
    available = max(0, stop - reserved - possible_movable)
    return dict(cutoffMs=stop, fixedOccupiedMs=reserved, maximumMovableOccupiedMs=possible_movable,
                availableLowerMs=available, pureProcessingUpperMs=pure, idleLowerMs=max(0, available - pure))


def maximum_prefix_idle(fixed, appointments, supply, cutoff):
    """Return the strongest prefix witness before a specified optimistic start.

    All clocks are integer milliseconds from the origin. Appointments supply
    an envelope of possible starts plus duration. Their individually maximal
    intersections may overlap, so debiting all of them only weakens the result.
    An operation reaching across the cutoff contributes its possible partial
    processing before it.
    """
    fixed, appointments, supply = _merged(fixed), tuple(appointments), tuple(supply)
    if (type(cutoff) is not int or cutoff < 0
            or any(type(value) is not int for span in (*fixed, *appointments, *supply) for value in span)
            or any(first > last or duration <= 0 for first, last, duration in appointments)
            or any(duration <= 0 for _, duration in supply)):
        raise ValueError('Prefix idle requires ordered integer clocks and positive durations')
    movable = []
    for first, last, duration in appointments:
        best = max(first, min(0, last))
        movable.append((best, best + duration))
    points = {0, cutoff}
    for left, right in (*fixed, *movable, *((ready, ready + duration) for ready, duration in supply)):
        points.update(point for point in (left, right) if 0 < point < cutoff)
    # Away from these breakpoints the untruncated deficit is affine.
    return max((_prefix_at(fixed, movable, supply, stop) for stop in points),
               key=lambda row: (row['idleLowerMs'], -row['cutoffMs']))


def _exact_duration(value, scale, quantity=1):
    duration = Fraction(str(value)) * scale * quantity
    if duration.denominator != 1 or duration < 0:
        raise ValueError('The route prefix certificate needs integer-millisecond source durations')
    return duration.numerator


def _route_work(data, machines, chambers, fixed, anchors, origin):
    available_by_recipe = _availability(data, machines)
    recipes = {row['recipe']: row['cards'] for row in data['recipes']}
    restrictions = dedicated_card_types(data)
    card_minutes = data.get('cardSetupMinutes') or {}
    minimum_setup = {}
    machine_types = {machine['id']: machine['type'] for machine in machines}
    for recipe, by_type in available_by_recipe.items():
        for kind, devices in by_type.items():
            cards = [card for card in recipes[recipe] if card_type_allows(restrictions, card, kind)]
            for device in devices:
                prior, card, released = anchors.get(device, (None, None, 0))
                recipe_setup = REFERENCE_MINUTES * MIN if prior and prior != recipe else 0
                mount = min(_exact_duration(card_minutes.get(choice, REFERENCE_MINUTES), MIN)
                            for choice in cards) if card and card not in cards else 0
                # Both preparations may have happened for earlier Lots.
                # Their necessary duration starts at WIP release, independently of this Lot.
                minimum_setup[recipe, device] = released + recipe_setup + mount

    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    for index, row in enumerate(data['lots']):
        lot = row_key(index)
        if lot in excluded:
            continue
        quantity = int(row[3])
        if quantity <= 0 or quantity != row[3]:
            raise ValueError('Prefix routes require positive integral Lot quantities')
        route = _parse_route(data, flow_product(row[0], row[1], data['flows']))
        if not route:
            raise ValueError('Prefix routes require a known flow for every scoreable Lot')
        allowed = set(groups(row[2]))
        ready = integer_timestamp(row[4]) - origin
        for op_index, (step, recipe, amount) in enumerate(route):
            if step == 'QTIME1':
                ready += _exact_duration(amount, MIN)
            elif step == 'BAKE':
                duration = _exact_duration(amount + 2, HOUR)
                ready = min(gap(fixed[row['id']], max(0, ready), duration + 2*HOUR, presorted=True)
                            for row in chambers) + duration
            elif step.startswith('CP'):
                duration = _exact_duration(amount, MIN, quantity)
                by_machine = {
                    device: gap(fixed[device], max(0, ready, earliest), duration, presorted=True)
                    for (target_recipe, device), earliest in minimum_setup.items()
                    if recipe == target_recipe and machine_types[device] in allowed
                }
                if duration <= 0 or not by_machine:
                    raise ValueError('Prefix routes require positive eligible CP processing')
                yield _CpWork(lot, op_index, recipe, duration, by_machine)
                ready = min(by_machine.values()) + duration
            else:
                raise ValueError('Unknown production operation in prefix replay')


def _calendar_bounds(data, origin):
    machines, chambers, fixed_abs, appointments = _calendar(data, origin, keep_accepted_borrows=True)
    fixed_lower = {device: _merged((ceil(a-origin), floor(b-origin)) for a, b in spans)
                   for device, spans in fixed_abs.items()}
    fixed_upper = {device: _merged((floor(a-origin), ceil(b-origin)) for a, b in spans)
                   for device, spans in fixed_abs.items()}
    movable = {
        device: [(floor(first-origin), ceil(last-origin) - floor(duration), ceil(duration))
                 for duration, first, last in rows]
        for device, rows in appointments.items()
    }
    return machines, chambers, fixed_lower, fixed_upper, movable


def _anchor_states(machines, origin):
    states = {}
    for machine in machines:
        active = [wip for wip in machine['wip'] if integer_timestamp(wip['end']) >= origin]
        if len(active) != 1:
            continue
        wip = active[0]
        if wip.get('recipe') and integer_timestamp(wip['start']) < origin:
            states[machine['id']] = (wip['recipe'], None if wip.get('cardInferred') else wip.get('card'),
                                      integer_timestamp(wip['end']) - origin)
    return states


def _strongest_for_mask(jobs, allowed_types, selected_kind, recipe, machines, anchors, fixed, movable, cards):
    supplies = defaultdict(list)
    for job in jobs:
        for device, ready in job.first_by_machine.items():
            if machines[device] == selected_kind:
                supplies[device].append((ready, job.duration))

    witness = None
    for job in jobs:
        possible = {device for device in job.first_by_machine if machines[device] in allowed_types}
        if {machines[device] for device in possible} != {selected_kind}:
            continue
        rows = []
        for device in sorted(possible):
            carry = anchors.get(device)
            if carry is not None and carry[0] != recipe:
                # The verified cap already accounts for every counted change.
                # A carried recipe cannot be newly installed on this device.
                continue
            if carry is not None and carry[1] and carry[1] not in cards:
                continue
            if carry is None or carry[1] is None:
                # An uncertain card can reserve some preparation in the prefix.
                rows.append(dict(machine=device, idleLowerMs=0))
                continue
            cutoff = job.first_by_machine[device]
            row = maximum_prefix_idle(fixed[device], movable.get(device, ()), supplies[device], cutoff)
            rows.append(dict(machine=device, earliestTargetStartMs=cutoff, **row))
        idle = min((row['idleLowerMs'] for row in rows), default=0)
        if witness is None or idle > witness['minimumIdleMs']:
            witness = dict(targetLotKey=job.lot_key, targetOpIndex=job.op_index, minimumIdleMs=idle,
                           eligibleDevices=rows)
    return witness or dict(minimumIdleMs=0, eligibleDevices=[])


def carried_recipe_prefix_idle(data, *, machine_type, recipe, cover):
    """Recalculate idle from an already source-verified saturated joint cover.

    A candidate device with a known carried recipe and card can run only
    that same state until an assigned carried-recipe job starts. Leaving
    the state and returning, or remounting a known card, would spend a
    counted transition beyond the already saturated budget. Hence the
    prefix deficit represents available machine time with neither processing
    nor preparation and is disjoint from the typed card preparation charge.

    Use the per-mask witnesses when checking individual cover rows. The
    aggregate minimum applies to every row that selects the target type.
    """
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    fingerprint = input_fingerprint(data)
    if cover.get('jointStatus') != 'COMPLETE' or cover.get('inputSha256') != fingerprint:
        raise ValueError('Prefix idle requires a source-matched complete saturated joint cover')
    names, ordered_recipes = cover['typeOrder'], cover['jointRecipeOrder']
    kind = clean_type(machine_type)
    if kind not in names or recipe not in ordered_recipes:
        raise ValueError('Unknown CP type or recipe in prefix idle request')
    if (len(set(names)) != len(names) or len(set(ordered_recipes)) != len(ordered_recipes)
            or any(len(row) != len(ordered_recipes)
                   or any(type(mask) is not int or not 0 < mask < (1 << len(names)) for mask in row)
                   for row in cover['jointTypeMasks'])):
        raise ValueError('Invalid type or recipe ordering in the joint cover')
    recipe_index = ordered_recipes.index(recipe)
    selected_bit = 1 << names.index(kind)
    masks = {row[recipe_index] for row in cover['jointTypeMasks'] if row[recipe_index] & selected_bit}
    origin = integer_timestamp(data['meta']['start'])
    machines, chambers, fixed_lower, fixed_upper, movable = _calendar_bounds(data, origin)
    anchors = _anchor_states(machines, origin)
    kinds = {row['id']: row['type'] for row in machines}
    restrictions = dedicated_card_types(data)
    if not any(state[0] == recipe and kinds[device] == kind for device, state in anchors.items()):
        raise ValueError('The prefix recipe needs a known carry-in on the selected CP type')
    cards = {card for row in data['recipes'] if row['recipe'] == recipe for card in row['cards']
             if card_type_allows(restrictions, card, kind)}
    jobs = tuple(job for job in _route_work(data, machines, chambers, fixed_lower, anchors, origin)
                 if job.recipe == recipe)
    checked = []
    for mask in sorted(masks):
        allowed_types = {name for i, name in enumerate(names) if mask & (1 << i)}
        witness = _strongest_for_mask(jobs, allowed_types, kind, recipe, kinds, anchors, fixed_upper, movable, cards)
        checked.append(dict(recipeTypeMask=mask, **witness))
    return dict(inputSha256=fingerprint, machineType=kind, recipe=recipe,
                minimumIdleMs=min((row['minimumIdleMs'] for row in checked), default=0), maskWitnesses=checked)


def joint_profile_prefix_idle_certificate(data, *, threshold, regions, machine_type, recipe):
    """Replay typed card capacity and record the extra strict exclusions."""
    from exact_profile_anchor_certificate import EXCLUDED, joint_profile_anchor_certificate

    base = joint_profile_anchor_certificate(data, threshold=threshold, regions=regions, typed_card_cover=True)
    selected = [profile['fixedJointProfile'] for profile in base['profiles']]
    if not selected:
        raise ValueError('There are no joint profiles to check for additional prefix idle')
    cover = dict(jointStatus='COMPLETE', inputSha256=base['inputSha256'], typeOrder=base['typeOrder'],
                 jointRecipeOrder=selected[0]['recipeOrder'], jointTypeMasks=[row['typeMasks'] for row in selected])
    prefix = carried_recipe_prefix_idle(data, machine_type=machine_type, recipe=recipe, cover=cover)
    kind = prefix['machineType']
    anchor_set = [row for row in base['anchorProvenance'] if row['recipe'] == recipe and row['machineType'] == kind]
    if len(anchor_set) != 1:
        raise ValueError('The prefix recipe needs a verified carry-in on the selected CP type')
    old_idle = anchor_set[0]['minimumIdleMs']
    checked = {row['recipeTypeMask']: row for row in prefix['maskWitnesses']}
    results = []
    for profile, selector in zip(base['profiles'], selected):
        mask = dict(zip(selector['recipeOrder'], selector['typeMasks']))[recipe]
        if mask not in checked:
            continue
        idle = checked[mask]['minimumIdleMs']
        added = max(0, idle - old_idle)
        rows = [dict(types=row['types'], oldExcessMs=row['excessMs'],
                     excessMs=row['excessMs'] + (added if kind in row['types'] else 0))
                for row in profile['regions']]
        if profile['outcome'] != EXCLUDED and any(row['excessMs'] > 0 for row in rows):
            results.append(dict(profileIndex=profile['profileIndex'], profileSha256=profile['profileSha256'],
                                recipeTypeMask=mask, additionalIdleMs=added, regions=rows))
    record = dict(method='saturated-carried-recipe-prefix-idle', scope=base['scope'], inputSha256=base['inputSha256'],
                  typedCardCertificateSha256=base['certificateSha256'], jointTableSha256=base['jointTableSha256'],
                  threshold=threshold, regions=base['regions'], machineType=kind, recipe=recipe,
                  completeMonthlyWafers=base['completeMonthlyWafers'], baseExcludedProfileCount=base['excludedProfileCount'],
                  jointProfileCount=base['profileCount'],
                  alreadyChargedIdleMs=old_idle, maskWitnesses=prefix['maskWitnesses'],
                  newlyExcludedProfiles=results, excludedProfileCount=base['excludedProfileCount'] + len(results))
    return record | {'certificateSha256': _digest(record)}


def replay_joint_profile_prefix_idle_certificate(data, evidence):
    """Require the capacity, devices and strict exclusions to replay from source."""
    result = joint_profile_prefix_idle_certificate(data, threshold=evidence['threshold'], regions=evidence['regions'],
                                                   machine_type=evidence['machineType'], recipe=evidence['recipe'])
    if result != evidence:
        raise ValueError('The carried-state prefix evidence differs from the exact source replay')
    return result
