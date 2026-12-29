"""Integer capacity exclusion for an absolute full-delivery deadline."""

from collections import defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from math import ceil, floor

from changeovers import REFERENCE_MINUTES
from exact_changeover_bound import _machine_masks
from input_rules import flow_product, parse_datetime, resolve_wip, row_key
from platforms import clean_type, normalize_platforms
from scheduler import DAY, HOUR, MIN, _parse_route, calendar_snapshot, groups, input_fingerprint


METHOD = 'full-delivery-cp-region-deadline'
SCOPE = 'full-monthly-delivery-with-accepted-production-appointments'
GRACE_WINDOWS = ('expanded', 'source-nominal')
SOURCE_PATHS = ('tools/exact_time_bound.py', 'backend/exact_full_delivery_time_bound.py',
                'backend/exact_changeover_bound.py', 'backend/scheduler.py', 'backend/input_rules.py',
                'backend/platforms.py', 'backend/changeovers.py', 'backend/diagnostics.py',
                'backend/borrow_rules.py')
TYPED_CARD_SOURCE_PATHS = SOURCE_PATHS + ('backend/exact_typed_card_cover.py',
                                         'backend/exact_weighted_changeover_bound.py')
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def integer_timestamp(value):
    delta = parse_datetime(value).astimezone(timezone.utc) - _EPOCH
    if delta.microseconds % 1000:
        raise ValueError('This deadline certificate requires integer-millisecond source dates')
    return delta.days * DAY + delta.seconds * 1000 + delta.microseconds // 1000


def _duration(value, scale):
    return Fraction(str(value)) * scale


def _appointment_duration(value):
    duration = _duration(value, HOUR)
    if duration.denominator != 1 or duration <= 0:
        raise ValueError('This deadline certificate requires positive integral appointment durations')
    return duration.numerator


def _day(value):
    return ((value + 8 * HOUR) // DAY) * DAY - 8 * HOUR


def _overlap(left, right, first, last):
    return max(0, min(right, last) - max(left, first))


def _fixed_overlap(spans, first, last):
    end, total = first, 0
    for left, right in sorted(spans):
        left, right = max(left, first, end), min(right, last)
        if left < right:
            total += right - left
            end = right
    return total


def _minimum_overlap(windows, duration, first, last):
    if not windows:
        raise ValueError('An accepted calendar request has no legal time window')
    # The overlap length is unimodal as a function of the appointment start.
    # The minimum on each continuous start window is reached at an endpoint.
    return min(_overlap(t, t+duration, first, last) for window in windows for t in window)


def _pm_windows(row, duration):
    first = _day(integer_timestamp(row['early']))
    last = _day(integer_timestamp(row['over'])) + DAY - duration
    return [(day+8*HOUR, min(day+15*HOUR, last)) for day in range(first, last+1, DAY) if day+8*HOUR <= last]


def _borrow_windows(row, nominal, max_delay):
    if row.get('start'):
        first = last = integer_timestamp(row['start'])
    else:
        day = _day(integer_timestamp(row['date']))
        first, last = day + 8 * HOUR, day + 15 * HOUR
    windows = [(first, last)]
    if max_delay:
        # The exception uses the preplaced nominal start, not a subsequently
        # moved ordinary start. Close the strict lower edge for the relaxation.
        windows.append((floor(nominal), ceil(nominal) + max_delay))
    return windows


def _region_calendar(data, options, machine_ids, origin, cutoff):
    fixed = defaultdict(list)
    for field in ('wip', 'downtime'):
        for row in data.get(field, ()):
            if row.get('eqp') in machine_ids and not row.get('chamber'):
                fixed[row['eqp']].append((integer_timestamp(row['start']), integer_timestamp(row['end'])))
    pm_load = pm_count = 0
    for row in data.get('pm', ()):
        if row['eqp'] not in machine_ids:
            continue
        duration = _appointment_duration(row['hours'])
        if row.get('start'):
            begin = integer_timestamp(row['start'])
            fixed[row['eqp']].append((begin, begin+duration))
        else:
            pm_load += _minimum_overlap(_pm_windows(row, duration), duration, origin, cutoff)
            pm_count += 1
    accepted, issues = calendar_snapshot(data)
    if issues:
        raise ValueError('The source calendar has invalid maintenance or executed reservations')
    grace = bool(options.get('borrowTwoWaferGrace', data.get('borrowTwoWaferGrace', False)))
    max_delay = ceil(max((2 * _duration(amount, MIN) for route in data['flows'].values()
                          for step, _, amount in route if step.startswith('CP')), default=0)) if grace else 0
    borrow_load = borrow_source_load = borrow_count = 0
    for record in accepted:
        if record['eqp'] not in machine_ids or record['status'] != 'on-time':
            continue
        row = record['req']
        duration = _appointment_duration(row['hours'])
        if row.get('executed'):
            begin = integer_timestamp(row['start'])
            fixed[row['eqp']].append((begin, begin+duration))
        else:
            windows = _borrow_windows(row, record['start'], max_delay)
            borrow_source_load += _minimum_overlap(windows, duration, origin, cutoff)
            # The certificate admits a larger window even if the grace anchor
            # followed the latest ordinary appointment start.
            if max_delay:
                windows.append((windows[0][1], windows[0][1]+max_delay))
            borrow_load += _minimum_overlap(windows, duration, origin, cutoff)
            borrow_count += 1
    occupied = sum(_fixed_overlap(spans, origin, cutoff) for spans in fixed.values())
    gross = len(machine_ids) * (cutoff-origin)
    return dict(grossCapacityMs=gross, fixedUnionMs=occupied, minimumMovablePmMs=pm_load,
                minimumAcceptedBorrowMs=borrow_load, minimumAcceptedBorrowSourceNominalMs=borrow_source_load,
                movablePmCount=pm_count, acceptedBorrowCount=borrow_count, borrowGraceEnabled=grace,
                optimisticMaxTwoWaferDelayMs=max_delay,
                capacityUpperMs=max(0, gross-occupied-pm_load-borrow_load),
                capacityUpperSourceNominalMs=max(0, gross-occupied-pm_load-borrow_source_load))


def _forced_routes(data, machines, region):
    by_group, by_recipe = _machine_masks(data, machines)
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    cp_work = defaultdict(int)
    wafers = 0
    for index, lot in enumerate(data['lots']):
        if row_key(index) in excluded:
            continue
        count = int(lot[3])
        if count <= 0 or count != lot[3]:
            raise ValueError('Full delivery requires positive integral Lot quantities')
        product = flow_product(lot[0], lot[1], data['flows'])
        route = _parse_route(data, product)
        if not route:
            raise ValueError('Full delivery requires a known route for every scoreable lot')
        wafers += count
        platforms = sum(by_group.get(group, 0) for group in set(groups(lot[2])))
        for step, recipe, amount in route:
            if not step.startswith('CP'):
                continue
            allowed = platforms & by_recipe.get(recipe, 0)
            duration = _duration(amount, MIN) * count
            if not allowed or duration <= 0:
                raise ValueError('Full delivery requires an eligible RUN machine and positive CP duration')
            if allowed & ~region == 0:
                cp_work[recipe] += floor(duration)
    return dict(cp_work), wafers


def _carry_states(data, machine_ids, origin, cutoff):
    pre = set()
    recipes, cards = set(), set()
    known_recipes = known_cards = True
    for row in data['wip']:
        machine = row.get('eqp')
        if machine not in machine_ids or row.get('chamber'):
            continue
        left, right = integer_timestamp(row['start']), integer_timestamp(row['end'])
        if right < origin or left > cutoff:
            continue
        if left < origin:
            pre.add(machine)
        if row.get('recipe'):
            recipes.add(row['recipe'])
        else:
            known_recipes = False
        if row.get('card') and not row.get('cardInferred'):
            cards.add(row['card'])
        else:
            known_cards = False
    full_anchor = pre == machine_ids
    return recipes, cards, full_anchor and known_recipes, full_anchor and known_cards


def _card_families(data, forced_recipes):
    recipes, neighbors = {}, defaultdict(set)
    for row in data.get('recipes', ()):
        recipe = row['recipe']
        recipes[recipe] = set(row['cards'])
        for card in recipes[recipe]:
            neighbors[card].add(recipe)
    pending = set(forced_recipes)
    while pending:
        visits = [min(pending)]
        seen, cards = set(), set()
        while visits:
            recipe = visits.pop()
            if recipe in seen:
                continue
            seen.add(recipe)
            for card in recipes[recipe] - cards:
                cards.add(card)
                visits.extend(neighbors[card] - seen)
        pending -= seen
        yield cards


def _typed_mounts(data, machines, selected, types, origin, cutoff):
    from exact_typed_card_cover import minimum_card_mount, type_card_requirements

    result = {}
    for kind in types:
        indices = {index for index in selected if machines[index]['type'] == kind}
        _, cards, _, known = _carry_states(data, {machines[index]['id'] for index in indices}, origin, cutoff)
        forced, _ = _forced_routes(data, machines, sum(1 << index for index in indices))
        requirements, costs = type_card_requirements(data, (kind,), {0: cards}, 0 if known else 1)
        result[kind] = minimum_card_mount(requirements[0], costs, forced)
    return result


def full_delivery_time_bound(data, *, types, cutoff_ms, options=None, grace_window='expanded', typed_card_cover=False):
    """Exclude a cutoff when obligatory CP work exceeds usable group capacity.

    A schedule delivering all scorable lots by the cutoff must perform the
    forced pure processing, its novel recipe preparation, and its first card
    mounts before then. Future calendars retain their original legal windows.
    Unknown carry-in conservatively disables the corresponding setup charge.
    """
    if type(cutoff_ms) is not int:
        raise ValueError('A cutoff must be an absolute integer millisecond')
    if grace_window not in GRACE_WINDOWS:
        raise ValueError('Unknown borrowing grace window')
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    origin = integer_timestamp(data['meta']['start'])
    days = data['meta']['days']
    if int(days) != days or days <= 0:
        raise ValueError('The planning month must have an integral positive day count')
    month_end = origin + int(days) * DAY
    if not origin < cutoff_ms <= month_end:
        raise ValueError('The cutoff must be within the source planning month')
    types = sorted({clean_type(group) for group in types})
    machines = [dict(row, available=row['status'] == 'RUN') for row in data['eqp'] if 'OVEN' not in row['type']]
    selected = {index for index, row in enumerate(machines) if row['available'] and row['type'] in types}
    if not types or {machines[index]['type'] for index in selected} != set(types):
        raise ValueError('Every selected CP type needs a RUN machine')
    ids = {machines[index]['id'] for index in selected}
    forced, wafers = _forced_routes(data, machines, sum(1 << index for index in selected))
    recipes, cards, recipe_known, card_known = _carry_states(data, ids, origin, cutoff_ms)
    introductions = len(forced.keys() - recipes) if recipe_known else 0
    recipe_prep = introductions * REFERENCE_MINUTES * MIN
    card_delays = data.get('cardSetupMinutes') or {}
    if any(_duration(value, MIN) < 0 for value in card_delays.values()):
        raise ValueError('Card mounting durations must be nonnegative')
    mounts = [min(floor(_duration(card_delays.get(card, REFERENCE_MINUTES), MIN)) for card in family)
              for family in _card_families(data, forced) if card_known and not cards.intersection(family)]
    pure, legacy_card_prep = sum(forced.values()), sum(mounts)
    typed = _typed_mounts(data, machines, selected, types, origin, cutoff_ms) if typed_card_cover else {}
    card_prep = max(legacy_card_prep, sum(typed.values()))
    required = pure + recipe_prep + card_prep
    calendar = _region_calendar(data, options or {}, ids, origin, cutoff_ms)
    # Production diagnostics compare the claimed grace anchor with the
    # source calendar snapshot. The expanded mode also permits a later anchor.
    capacity_field = 'capacityUpperMs' if grace_window == 'expanded' else 'capacityUpperSourceNominalMs'
    shortage = required - calendar[capacity_field]
    excluded = shortage > 0
    lower = ({objective: {'strictlyAfterMs': cutoff_ms} for objective in ('lastLot', 'occupiedThrough')}
             if excluded else {})
    result = dict(method=METHOD, scope=SCOPE, inputSha256=input_fingerprint(data),
                status='CUTOFF_EXCLUDED' if excluded else 'INCONCLUSIVE', requiredMonthlyWafers=wafers,
                types=types, machineCount=len(ids), cutoffMs=cutoff_ms, originMs=origin, monthEndMs=month_end,
                graceWindow=grace_window, usedCapacityUpperMs=calendar[capacity_field],
                forcedRecipeCount=len(forced), knownRecipeCarry=recipe_known, knownCardCarry=card_known,
                requiredPureProcessingMs=pure, forcedRecipeIntroductions=introductions,
                requiredRecipePreparationMs=recipe_prep, forcedCardComponents=len(mounts),
                requiredCardMountingMs=card_prep, mandatoryWorkMs=required, capacity=calendar,
                shortageMs=shortage, lowerBounds=lower)
    if typed_card_cover:
        result.update(typedCardCover=True, legacyCardMountingMs=legacy_card_prep, typedCardMountingMs=typed)
    return result
