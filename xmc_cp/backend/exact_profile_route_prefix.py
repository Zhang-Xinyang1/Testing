"""Necessary CP processing start times with ordinary appointments and route precedence."""

from collections import defaultdict

from changeovers import REFERENCE_MINUTES
from exact_bake_resources import WARMUP
from exact_full_delivery_time_bound import integer_timestamp
from exact_grid_device_capacity import grid_device_capacity_certificate
from exact_ordinary_time_grid import CP_STEPS, _duration
from input_rules import flow_product, resolve_wip, row_key
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from scheduler import HOUR, MIN, _parse_route, groups


def _appointment_bounds(devices):
    result = {}
    for machine, device in devices.items():
        # (Latest possible appointment start, earliest possible appointment end).
        fixed = [(row['startMs'], row['endMs']) for row in device['fixedBlockers']]
        movable = [(row['latestStartMs'], row['earliestStartMs'] + row['durationMs'])
                   for row in device['movableAppointments']]
        result[machine] = fixed + movable
    return result


def _first_processing_start(appointments, earliest, duration):
    """Jump over appointment conflicts, keeping exact contact at either end."""
    start = earliest
    while True:
        next_start = max((release for latest, release in appointments
                          if start < release and start + duration > latest), default=start)
        if next_start == start:
            return start
        start = next_start


def _carry_states(data, machines, origin):
    future_or_active = defaultdict(list)
    for row in data['wip']:
        machine = row.get('eqp')
        if machine not in machines or row.get('chamber'):
            continue
        end = integer_timestamp(row['end'])
        if end >= origin:
            future_or_active[machine].append((row, end))
    anchors = {}
    for machine, rows in future_or_active.items():
        if len(rows) == 1:
            row, end = rows[0]
            if integer_timestamp(row['start']) <= origin:
                card = None if row.get('cardInferred') else row.get('card')
                anchors[machine] = (end, row.get('recipe'), card)
    return anchors


def _cp_domains(data, devices, anchors):
    restrictions = dedicated_card_types(data)
    card_minutes = data.get('cardSetupMinutes') or {}
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints') or ()}
    recipes = data.get('recipes') or ()
    # A production state with an unknown recipe or card can erase a known
    # predecessor state. In that case the calendar still gives the WIP bound.
    known_recipes = all(row['recipe'] for row in recipes)
    known_cards = all(all(row['cards']) for row in recipes)
    earliest = {}
    for row in recipes:
        recipe = row['recipe']
        candidates = {}
        for machine, device in devices.items():
            kind = device['machineType']
            if not device['available'] or (machine, recipe) in forbidden:
                continue
            cards = [card for card in row['cards'] if card_type_allows(restrictions, card, kind)]
            if not cards:
                continue
            anchor_end, previous_recipe, previous_card = anchors.get(machine, (0, None, None))
            recipe_ms = REFERENCE_MINUTES * MIN if known_recipes and previous_recipe and previous_recipe != recipe else 0
            card_ms = (min(_duration(card_minutes.get(card, REFERENCE_MINUTES), MIN,
                                     'Incoming card preparation time', allow_zero=True) for card in cards)
                       if known_cards and previous_card and previous_card not in cards else 0)
            # Any intervening production may pay the preparation ahead of this Lot.
            candidates[machine] = anchor_end + recipe_ms + card_ms
        earliest[recipe] = candidates
    return earliest


def _source_routes(data):
    flows = data.get('flows') or {}
    parsed = {}
    for product in flows:
        ops = []
        for step, recipe, amount in _parse_route(data, product):
            if step == 'BAKE':
                elapsed = WARMUP + _duration(amount, HOUR, 'BAKE processing time')
            else:
                elapsed = _duration(amount, MIN, 'CP per-wafer or QTIME duration')
            ops.append((step, recipe, elapsed))
        parsed[product] = ops

    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    for index, row in enumerate(data.get('lots') or ()):
        lot = row_key(index)
        if lot in excluded:
            continue
        route = parsed[flow_product(row[0], row[1], flows)]
        quantity = int(row[3])  # The source device certificate has checked every count.
        ops = [(step, recipe, elapsed * quantity if step in CP_STEPS else elapsed)
               for step, recipe, elapsed in route]
        yield lot, integer_timestamp(row[4]), set(groups(row[2])), ops


def profile_route_earliest(data, device_capacity, operation_domains):
    """Return earliest pure CP starts by allowed device in the full-delivery source grid.

    Each scheduled CP operation must have a supplied (durationMs, machines)
    domain. A supplied branch may exclude source-eligible machines. Results
    use the branch as given, and empty per-operation results can stop the
    replay. BAKE contributes warmup and time to release. QTIME elapsed time
    is exact. A CP choice must leave at least the remaining route duration
    before cutoff. Appointments are tested independently over their windows.
    """
    replayed = grid_device_capacity_certificate(data)
    if device_capacity != replayed:
        raise ValueError('Device capacity does not replay from the frozen ordinary production input')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    devices = replayed['devices']
    origin, cutoff = replayed['originMs'], replayed['lastMonthlyFinishMs']
    routes = list(_source_routes(data))
    keys = {(lot, index) for lot, _, _, route in routes
            for index, (step, _, _) in enumerate(route) if step in CP_STEPS}
    if keys != operation_domains.keys():
        raise ValueError('CP domains must cover exactly the schedulable source operations')

    appointments = _appointment_bounds(devices)
    initial_bounds = _cp_domains(data, devices, _carry_states(data, devices, origin))
    result = {}
    for lot, release, types, route in routes:
        ready = release
        tail = sum(duration for _, _, duration in route)
        for index, (step, recipe, duration) in enumerate(route):
            tail -= duration
            # Leading QTIME starts at the actual Lot release even before the
            # month. The origin is the lower limit for equipment occupancy.
            if step != 'QTIME1':
                ready = max(origin, ready)
            if step not in CP_STEPS:
                ready += duration
                continue
            key = lot, index
            supplied_duration, allowed_machines = operation_domains[key]
            if type(supplied_duration) is not int or supplied_duration != duration:
                raise ValueError('CP domain duration differs from frozen pure-processing time')
            recipe_bounds = initial_bounds.get(recipe, {})
            choice = sorted(set(allowed_machines))
            if any(machine not in recipe_bounds or devices[machine]['machineType'] not in types for machine in choice):
                raise ValueError('CP domain includes a source-ineligible machine')
            starts = {}
            for machine in choice:
                start = _first_processing_start(appointments[machine], max(ready, recipe_bounds[machine]), duration)
                if start + duration + tail <= cutoff:
                    starts[machine] = start
            result[key] = starts
            if not starts:
                return result
            ready = min(starts.values()) + duration
    return result
