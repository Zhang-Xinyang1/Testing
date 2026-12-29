"""Certify an integer source time grid after covering the borrow rule by ordinary windows."""

from collections import defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from math import gcd, isfinite

from borrow_rules import nominal_window
from changeovers import REFERENCE_MINUTES
from exact_bake_resources import COOLDOWN, PROCESSING, WARMUP
from input_rules import flow_product, parse_datetime, resolve_wip
from platforms import normalize_platforms
from scheduler import (DAY, HOUR, MIN, _parse_route, initialize_resources, input_fingerprint,
                       local_day, parse_date, place_plans)


CP_STEPS = frozenset(('CP1', 'CP2', 'CP3', 'CP4'))
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# The production TimeGrid accepts this much representation error after converting
# an observed floating product to integer microseconds. Decimal exactness is
# checked separately before applying that tolerance.
EXPANSION_TOLERANCE_MS = 1e-7


def _integer_ms(value, label):
    if type(value) not in (int, float) or (type(value) is float and (not isfinite(value) or not value.is_integer())):
        raise ValueError(f'{label} is not an exact integer millisecond')
    return int(value)


def _instant(value, label):
    date = parse_datetime(value)
    if date.microsecond % 1000:
        raise ValueError(f'{label} has sub-millisecond source precision')
    delta = date - EPOCH
    milliseconds = delta.days * DAY + delta.seconds * 1000 + delta.microseconds // 1000
    if parse_date(value) != milliseconds:
        raise ValueError(f'{label} differs from the exact source instant in the production calendar')
    return milliseconds


def _duration(value, unit, label, *, allow_zero=False):
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
        raise ValueError(f'{label} must be a finite numeric duration')
    exact = Fraction(str(value)) * unit
    if exact.denominator != 1 or exact < 0 or (not allow_zero and not exact):
        raise ValueError(f'{label} must be {"nonnegative" if allow_zero else "positive"} and exactly representable in milliseconds')
    milliseconds = int(exact)
    if abs(value * unit - milliseconds) > EXPANSION_TOLERANCE_MS:
        raise ValueError(f'{label} differs from the exact source duration in production arithmetic')
    return milliseconds


def _route_constants(data, lengths):
    rates = []
    flows = data.get('flows') or {}
    routes = {}
    for product in flows:
        route = []
        for step, _, amount in _parse_route(data, product):
            if step in CP_STEPS:
                duration = _duration(amount, MIN, 'CP per-wafer time')
                rates.append(duration)
            elif step == 'BAKE':
                duration = _duration(amount, HOUR, 'BAKE processing time')
                if duration != PROCESSING:
                    raise ValueError('BAKE process duration differs from the supported production batch')
                lengths['bake'].extend((WARMUP, duration, COOLDOWN, WARMUP + duration,
                                        WARMUP + duration + COOLDOWN))
            elif step == 'QTIME1':
                duration = _duration(amount, MIN, 'QTIME duration')
                lengths['qtime'].append(duration)
            else:
                raise ValueError(f'Unsupported route operation {step}')
            route.append((step, amount, duration))
        routes[product] = route

    lengths['cpPerWafer'].extend(rates)
    for row in data.get('lots') or ():
        product = flow_product(row[0], row[1], flows)
        route = routes.get(product)
        if not route:
            raise ValueError('A source Lot has no supported production route')
        wafers = _duration(row[3], 1, 'Lot wafer count')
        for step, amount, duration in route:
            if step in CP_STEPS:
                total = duration * wafers
                if abs(amount * MIN * wafers - total) > EXPANSION_TOLERANCE_MS:
                    raise ValueError('CP Lot duration differs from the exact source duration in production arithmetic')
                lengths['cpProcessing'].append(total)
    return max(rates, default=0)


def _source_calendars(data, origin, instants, lengths):
    ctx = dict(data=data, start=origin, machineMap={}, machines=[], eqpByType={}, chambers=[],
               wip=data['wip'], pmRecords=[], borrows=[])
    for row in ctx['wip']:
        fixed = bool(row.get('eqp') or row.get('chamber'))
        step = row.get('step')
        if step and step not in CP_STEPS | {'BAKE'}:
            raise ValueError(f'Unsupported fixed WIP operation {step}')
        if fixed:
            first, last = (_instant(row[key], f'WIP {key}') for key in ('start', 'end'))
            if first >= last:
                raise ValueError('Fixed WIP must have a positive occupancy interval')
        if row.get('timePerWafer') is not None:
            lengths['wip'].append(_duration(row['timePerWafer'], MIN, 'Fixed WIP per-wafer time'))
        instants['wip'].extend(_instant(row[key], f'WIP {key}') for key in ('start', 'end', 'pureStart', 'pureEnd')
                               if row.get(key))
    for row in data.get('downtime') or ():
        first, last = (_instant(row[key], f'Downtime {key}') for key in ('start', 'end'))
        if first >= last:
            raise ValueError('Downtime must have a positive occupancy interval')
        instants['downtime'].extend((first, last))

    initialize_resources(ctx)
    resources = ctx['machines'] + ctx['chambers']
    for row in ctx['wip']:
        if ((row.get('eqp') or row.get('chamber')) and
                not any(row in resource['wip'] and resource['eqp'] == row.get('eqp') for resource in resources)):
            raise ValueError('Fixed WIP does not resolve to a production resource')

    issues = place_plans(ctx)
    if issues:
        raise ValueError('Production could not place the complete frozen calendar')
    for resource in resources:
        for block in resource['reserved'] + resource['pm']:
            instants['placedResourceBlocks'].extend(_integer_ms(value, 'Production resource boundary') for value in block)
    return ctx


def _appointments(data, origin, max_cp, instants, lengths):
    maintenance, borrows = [], []
    pm_lengths = []
    for row in data.get('pm') or ():
        duration = _duration(row['hours'], HOUR, 'PM duration')
        lengths['maintenance'].append(duration)
        early, over = (_instant(row[key], f'PM {key}') for key in ('early', 'over'))
        stop = local_day(over) + DAY
        instants['maintenance'].extend((early, over, local_day(early), stop, stop - duration))
        instants['maintenance'].extend(_instant(row[key], f'PM {key}') for key in ('due', 'start') if row.get(key))
        pm_lengths.append(duration)
    borrow_requests = {}
    for index, row in enumerate(data.get('borrow') or (), 1):
        duration = _duration(row['hours'], HOUR, 'Borrow duration')
        lengths['borrow'].append(duration)
        source_dates = {key: _instant(row[key], f'Borrow {key}') for key in ('start', 'date') if row.get(key)}
        instants['borrow'].extend(source_dates.values())
        borrow_requests[f'BR-{index:02d}'] = (row, duration, source_dates)

    ctx = _source_calendars(data, origin, instants, lengths)
    if len(ctx['pmRecords']) != len(pm_lengths) or len(ctx['borrows']) != len(borrow_requests):
        raise ValueError('Production did not place the complete frozen appointment population')
    for record in ctx['pmRecords']:
        start = _integer_ms(record['start'], 'Placed PM start')
        end = _integer_ms(record['end'], 'Placed PM end')
        if record['status'] != 'window' or end - start != pm_lengths[int(record['id'][3:]) - 1]:
            raise ValueError('Placed maintenance does not have its exact source duration')
        maintenance.append(dict(id=record['id'], startMs=start, endMs=end, fixed=record['fixed']))

    maximum_delay = 2 * max_cp
    for record in ctx['borrows']:
        row, duration, source_dates = borrow_requests[record['id']]
        if record['status'] != 'on-time' or not record.get('reserved') or record['req'] != row:
            raise ValueError('A source borrow cannot be represented as an accepted ordinary appointment')
        start = _integer_ms(record['start'], 'Placed borrow start')
        end = _integer_ms(record['end'], 'Placed borrow end')
        if 'start' in source_dates:
            first = last = source_dates['start']
        else:
            day = local_day(source_dates['date'])
            first, last = day + 8 * HOUR, day + 15 * HOUR
        if (first, last) != nominal_window(row) or end - start != duration or not first <= start <= last:
            raise ValueError('Placed borrow differs from the exact production ordinary window or duration')
        grace_limit = start + (0 if row.get('executed') else maximum_delay)
        if grace_limit > last:
            raise ValueError('A possible two-wafer borrow lies outside its ordinary window')
        instants['borrow'].extend((first, last, first + duration, last + duration, grace_limit))
        borrows.append(dict(id=record['id'], nominalStartMs=start, nominalEndMs=end, ordinaryMinMs=first,
                            ordinaryMaxMs=last, conservativeGraceMaxMs=grace_limit, executed=bool(row.get('executed'))))
    return dict(borrows=borrows, maintenance=maintenance, maxGraceDelayMs=maximum_delay,
                minimumOrdinarySlackMs=min((row['ordinaryMaxMs'] - row['conservativeGraceMaxMs']
                                            for row in borrows), default=None))


def ordinary_time_grid_certificate(data):
    """Return a reproducible static grid and ordinary-window coverage, or raise ValueError.

    All constants are integer milliseconds. Absolute instants contribute as
    differences from the source month origin. This evidence covers only the
    source constants and borrow windows. A scheduling proof still needs to
    account for the solver's strict inequalities and any extra fixed clocks.
    """
    try:
        data = normalize_platforms(data)
        data['wip'] = resolve_wip(data)
        origin = _instant(data['meta']['start'], 'Period origin')
        days = data['meta']['days']
        if type(days) is not int or days <= 0:
            raise ValueError('Period days must be a positive whole number')
        month_end = origin + days * DAY
        instants, lengths = defaultdict(list), defaultdict(list)
        instants['period'].extend((origin, month_end))
        instants['releases'].extend(_instant(row[4], 'Lot release') for row in data.get('lots') or ())
        lengths['calendar'].extend((DAY, 8 * HOUR, 15 * HOUR))
        lengths['recipePreparation'].append(REFERENCE_MINUTES * MIN)
        lengths['cardPreparation'].extend(
            _duration(value, MIN, 'Card preparation duration', allow_zero=True)
            for value in (data.get('cardSetupMinutes') or {}).values()
        )
        max_cp = _route_constants(data, lengths)
        appointments = _appointments(data, origin, max_cp, instants, lengths)
        lengths['graceUpperDuration'].append(appointments['maxGraceDelayMs'])
        categories = {}
        for category in sorted(instants.keys() | lengths.keys()):
            values = [*lengths[category], *(instant - origin for instant in instants[category])]
            categories[category] = dict(count=len(values), quantumMs=gcd(*values))
        return dict(inputSha256=input_fingerprint(data), originMs=origin, monthEndMs=month_end,
                    quantumMs=gcd(*(item['quantumMs'] for item in categories.values())),
                    appointments=appointments, constantCategories=categories)
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError) as error:
        raise ValueError('Malformed source time-grid input') from error
