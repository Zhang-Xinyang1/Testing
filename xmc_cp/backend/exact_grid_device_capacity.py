"""Source-grid CP capacity and separate integer charged-work capacity per device."""

from collections import defaultdict
from math import gcd

from changeovers import REFERENCE_MINUTES
from exact_full_delivery_time_bound import _fixed_overlap, _minimum_overlap, _pm_windows, integer_timestamp
from exact_ordinary_time_grid import CP_STEPS, _duration, ordinary_time_grid_certificate
from input_rules import flow_product, resolve_wip, row_key
from platforms import normalize_platforms
from scheduler import MIN


METHOD = 'ordinary-source-grid-device-capacity'
SCOPE = 'full-monthly-delivery-on-the-reviewed-ordinary-source-grid'


def _charged_work_quantum(data):
    excluded = {row['lotKey'] for row in data['wip']}
    excluded.update(row['lotKey'] for row in (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    flows = data.get('flows') or {}
    per_wafer = {product: [_duration(amount, MIN, 'CP per-wafer time')
                           for step, _, amount in route if step in CP_STEPS]
                 for product, route in flows.items()}
    cp_quantum, operations = 0, 0
    for index, row in enumerate(data.get('lots') or ()):
        if row_key(index) in excluded:
            continue
        durations = per_wafer[flow_product(row[0], row[1], flows)]
        wafers = int(row[3])  # The source grid certificate already checked each wafer count.
        operations += len(durations)
        cp_quantum = gcd(cp_quantum, *(amount * wafers for amount in durations))
    recipe = REFERENCE_MINUTES * MIN  # Also the default incoming card preparation.
    cards = [_duration(value, MIN, 'Incoming card preparation time', allow_zero=True)
             for value in (data.get('cardSetupMinutes') or {}).values()]
    return dict(quantumMs=gcd(cp_quantum, recipe, *cards), cpProcessingQuantumMs=cp_quantum,
                cpOperationCount=operations, recipeAndDefaultCardPrepMs=recipe,
                listedCardPreparationQuantumMs=gcd(*cards), listedCardPreparationCount=len(cards))


def _calendar_bounds(data, clock, machines, cutoff):
    origin = clock['originMs']
    fixed, movable = defaultdict(list), defaultdict(list)
    for field in ('wip', 'downtime'):
        for row in data.get(field) or ():
            machine = row.get('eqp')
            if machine in machines and not row.get('chamber'):
                start, end = (integer_timestamp(row[key]) for key in ('start', 'end'))
                fixed[machine].append(dict(kind=field, startMs=start, endMs=end))

    def add_movable(machine, key, kind, duration, windows):
        minimum = _minimum_overlap(windows, duration, origin, cutoff)
        movable[machine].append(dict(id=key, kind=kind, durationMs=duration, legalStartWindowCount=len(windows),
                                     earliestStartMs=windows[0][0], latestStartMs=windows[-1][1],
                                     minimumOverlapMs=minimum))

    maintenance = data.get('pm') or ()
    for record in clock['appointments']['maintenance']:
        key = record['id']
        source = maintenance[int(key[3:]) - 1]
        machine = source['eqp']
        if machine not in machines:
            continue
        start, end = record['startMs'], record['endMs']
        if record['fixed']:
            fixed[machine].append(dict(id=key, kind='pm', startMs=start, endMs=end))
        else:
            windows = _pm_windows(source, end - start)
            add_movable(machine, key, 'pm', end - start, windows)

    borrow_requests = data.get('borrow') or ()
    for record in clock['appointments']['borrows']:
        key = record['id']
        machine = borrow_requests[int(key[3:]) - 1]['eqp']
        if machine not in machines:
            raise ValueError('An accepted borrow does not identify a CP device')
        start, end = record['nominalStartMs'], record['nominalEndMs']
        first, last = record['ordinaryMinMs'], record['ordinaryMaxMs']
        if first == last:
            fixed[machine].append(dict(id=key, kind='borrow', startMs=start, endMs=end))
        else:
            add_movable(machine, key, 'borrow', end - start, [(first, last)])
    return fixed, movable


def grid_device_capacity_certificate(data):
    """Rebuild CP calendars and round each device's capacity for charged work.

    Under the reviewed ordinary source-grid projection and full monthly delivery,
    all counted CP processing and its preparation fit between the origin and
    the last source-grid tick strictly before month end. Fixed blockers count
    as a union. Each accepted movable appointment charges only its minimum
    overlap over the original legal start windows. An actual feasible calendar
    avoids every joint overlap, so the independent overlap minima can be added.
    The separately rounded capacity bounds only processing and preparation.
    """
    clock = ordinary_time_grid_certificate(data)
    data = normalize_platforms(data)
    data['wip'] = resolve_wip(data)
    cutoff = clock['monthEndMs'] - clock['quantumMs']
    work = _charged_work_quantum(data)
    quantum = work['quantumMs']
    clock_length = cutoff - clock['originMs']
    machines = {}
    for row in data.get('eqp') or ():
        if 'OVEN' not in row['type']:
            if row['id'] in machines:
                raise ValueError('Duplicate CP device identifier')
            machines[row['id']] = row
    fixed, movable = _calendar_bounds(data, clock, machines, cutoff)
    devices, types = {}, {}
    for key, machine in machines.items():
        gross = clock_length if machine['status'] == 'RUN' else 0
        union = _fixed_overlap([(row['startMs'], row['endMs']) for row in fixed[key]], clock['originMs'], cutoff)
        minimum_pm = sum(row['minimumOverlapMs'] for row in movable[key] if row['kind'] == 'pm')
        minimum_borrow = sum(row['minimumOverlapMs'] for row in movable[key] if row['kind'] == 'borrow')
        capacity = max(0, gross - union - minimum_pm - minimum_borrow)
        rounded = capacity // quantum * quantum
        row = dict(machine=key, machineType=machine['type'], available=machine['status'] == 'RUN',
                   grossCapacityMs=gross, fixedUnionMs=union, minimumMovablePmMs=minimum_pm,
                   minimumMovableBorrowMs=minimum_borrow, capacityUpperMs=capacity,
                   chargedCapacityUpperMs=rounded, chargedRoundingLossMs=capacity-rounded,
                   fixedBlockers=fixed[key], movableAppointments=movable[key])
        devices[key] = row
        totals = types.setdefault(machine['type'],
                                  dict(capacityUpperMs=0, chargedCapacityUpperMs=0, chargedRoundingLossMs=0))
        for field in totals:
            totals[field] += row[field]
    return dict(method=METHOD, scope=SCOPE, inputSha256=clock['inputSha256'], sourceClock=clock,
                originMs=clock['originMs'], monthEndMs=clock['monthEndMs'], lastMonthlyFinishMs=cutoff,
                sourceTimeQuantumMs=clock['quantumMs'], chargedWorkQuantumMs=quantum,
                chargedWork=work, devices=devices, types=types)
