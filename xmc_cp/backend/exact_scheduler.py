"""CP-SAT route model and production result rendering for offline experiments."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import reduce
from hashlib import sha256
from itertools import combinations
from math import gcd, isfinite
from time import monotonic

from ortools import __version__ as ortools_version
from ortools.sat.python import cp_model

from borrow_rules import grace_evidence, observed_cp_task, observed_lots
from changeovers import REFERENCE_MINUTES, temperature_code
from exact_bake_pools import add_pooled_bake_resources
from exact_bake_resources import COOLDOWN, add_bake_resources
from exact_bake_sorted import add_sorted_bake_resources
from exact_calendar import AppointmentScope, add_flexible_calendars
from exact_capacity_cuts import add_cp_capacity_cuts
from exact_card_dominance import build_card_dominance
from exact_cp_resources import add_cp_resources
from exact_cp_sorted import add_sorted_cp_resources
from exact_group_neighborhood import directional_group_neighborhood
from exact_lazy_cp import add_lazy_cp_resources
from exact_lot_symmetry import (add_lot_ordering, add_release_ordering, canonical_lot_hint, equivalent_lot_classes,
                                release_order_classes)
from exact_neighborhood import group_retiming_operations, neighborhood_operations, parse_neighborhood_selection
from exact_monthly_cardinality import add_monthly_cardinality
from exact_partition import IDENTITY_FREE_BRANCHES, TYPE_BRANCH, add_partition_constraints, cp_machine_domains, parse_branch
from exact_route_bounds import derive_monthly_route_bounds
from exact_wafer_resume import add_wafer_pauses
from input_rules import flow_product, resolve_wip, row_key
from optimizer import overall_objective
from platforms import card_type_allows, dedicated_card_types, normalize_platforms
from production_rules import (WEEKLY_RESERVE, add_production_commitments, add_weekly_reserve,
                              prepare_production, reserve_windows, weekly_capacity)
from scheduler import (DAY, HOUR, MIN, _parse_route, groups, initialize_resources, local_day,
                       input_fingerprint, make_json_safe, merge_mps, pad, parse_date,
                       place_plans, render_decoded_schedule)


OBJECTIVES = ('completedWafers', 'monthlyChangeovers', 'wholeChangeovers',
              'lastLot', 'occupiedThrough')
MODES = ('full', 'nominal-calendar', 'fixed-order', 'fixed-order-calendar',
         'fixed-assignments', 'neighborhood')


def _micros(milliseconds):
    return round(milliseconds * 1000)


class TimeGrid:
    """Scale relative timestamps by a common divisor of all model constants."""

    def __init__(self, origin, instants, durations):
        self.origin = origin
        values = [_micros(value - origin) for value in instants]
        for value in durations:
            micros = _micros(value)
            if abs(micros / 1000 - value) > 1e-7:
                raise ValueError('工时无法精确表示为微秒：%s ms' % value)
            values.append(micros)
        self.quantum = reduce(gcd, values, 0) or 1

    def _ticks(self, microseconds):
        ticks, remainder = divmod(microseconds, self.quantum)
        if remainder:
            raise ValueError('时刻未对齐求解刻度：%s μs' % microseconds)
        return ticks

    def at(self, instant):
        return self._ticks(_micros(instant - self.origin))

    def first_at_or_after(self, instant):
        return -(-_micros(instant - self.origin) // self.quantum)

    def duration(self, milliseconds):
        return self._ticks(_micros(milliseconds))

    def absolute(self, ticks):
        return self.origin + self.milliseconds(ticks)

    def milliseconds(self, ticks):
        micros = ticks * self.quantum
        return micros // 1000 if micros % 1000 == 0 else micros / 1000


@dataclass
class Operation:
    lot_key: str
    op_index: int
    allowed_types: list
    step: str
    recipe: str
    minutes: float
    block_start: cp_model.IntVar
    start: cp_model.IntVar
    end: cp_model.IntVar
    present: object = None
    wafers: int | None = None
    recovery_machine: str | None = None
    pauses: tuple = ()


def _production_calendar(data, options, production=None):
    start = parse_date(data['meta']['start'])
    month_end = start + data['meta']['days'] * DAY
    ctx = dict(data=data, options=options, start=start, monthEnd=month_end,
               weekMeta={}, prodMps={}, prodPlatform={}, platformMps={},
               eqpByType={}, machineMap={}, machines=[], chambers=[], cards=[],
               lots=[], batches=[], pmRecords=[], borrows=[], wip=data['wip'], production=production,
               cancelledAppointments=[], appointmentIssues=[])
    for row in merge_mps(data.get('mps') or []):
        product, platform, planned = row['ppn'], row['platform'], row['mps']
        ctx['prodMps'][product] = planned
        ctx['prodPlatform'][product] = platform
        ctx['platformMps'][platform] = ctx['platformMps'].get(platform, 0) + planned
    if data.get('weekly'):
        for row in data['weekly']:
            ctx['weekMeta'][row['week']] = dict(week=row['week'], start=parse_date(row['start']),
                                                end=parse_date(row['end']) + DAY)
    else:
        from datetime import datetime, timezone

        cursor = start
        while cursor < month_end:
            week = 'W%d' % (len(ctx['weekMeta']) + 1)
            weekday = datetime.fromtimestamp((cursor + 8 * HOUR) / 1000, timezone.utc).weekday()
            sunday_based = (weekday + 1) % 7
            stop = min(month_end, cursor + (((7 - sunday_based) % 7) + 1) * DAY)
            ctx['weekMeta'][week] = dict(week=week, start=cursor, end=stop)
            cursor = stop
    initialize_resources(ctx)
    if production:
        from exact_calendar import prepare_production_appointments
        prepare_production_appointments(ctx, production['asOf'])
    else:
        errors = place_plans(ctx)
        if errors:
            raise ValueError('；'.join(errors))
    for resource in ctx['machines'] + ctx['chambers']:
        resource['_blocks'] = sorted(resource['pm'] + resource['reserved'])
    return ctx


def _load_lots(ctx):
    data = ctx['data']
    flows = data.get('flows') or {}
    production = ctx.get('production')
    progress = production['progress'] if production else {}
    excluded = {row['lotKey'] for row in ctx['wip'] if row['lotKey'] not in progress}
    excluded.update(row['lotKey'] for row in
                    (data.get('importDiagnostics') or {}).get('excludedLots', ()))
    recipe_cards = {row['recipe']: row['cards'] for row in data.get('recipes', ())}
    forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
    restrictions = dedicated_card_types(data)
    oven_available = any(chamber['available'] for chamber in ctx['chambers'])
    eligibility = {}

    def cp_eligible(types, recipe, recovery=None):
        key = tuple(types), recipe, recovery
        if key not in eligibility:
            eligibility[key] = any(
                (machine['available'] or machine['id'] == recovery) and machine['type'] in types
                and (machine['id'], recipe) not in forbidden
                and any(card_type_allows(restrictions, card, machine['type'])
                        for card in recipe_cards.get(recipe, ()))
                for machine in ctx['machines'])
        return eligibility[key]

    for index, row in enumerate(data.get('lots') or []):
        key = row_key(index)
        quantity = row[3]
        if type(quantity) not in (int, float) or not 1 <= quantity <= 25 or quantity != int(quantity):
            raise ValueError(f'Lot {row[0]}（{key}）的片数须为 1 至 25 的整数：{quantity!r}')
        if key in excluded:
            continue
        product = flow_product(row[0], row[1], flows)
        route = _parse_route(data, product)
        cp_minutes = [op[2] for op in route if str(op[0]).startswith('CP')]
        wafer = int(quantity)
        state = progress.get(key)
        offset = state['offset'] if state else 0
        lot = dict(key=key, id=row[0], prod=product, platform=row[2], type=row[2],
                   wafer=wafer, release=row[4], week=row[5], weeklyDue=row[6],
                   monthlyDue=row[7], priority=row[8], ops=route, cpCount=len(cp_minutes),
                   cpMinutesPerWafer=sum(cp_minutes), cpMinutes=sum(cp_minutes) * row[3],
                   cpTasks=[], routeTasks=[], bakeTasks=[], cpEnd=None, bakeStart=None,
                   bakeEnd=None, complete=float('inf'), monthEnd=ctx['monthEnd'],
                   weekEnd=parse_date(row[6]) + DAY, allowedTypes=groups(row[2]),
                   ready=parse_date(row[4]), status='unscheduled', index=0)
        if production:
            lot['mesLotKey'] = row[10] if len(row) > 10 else row[0]
        if state:
            lot.update(ready=state['ready'], routeOffset=offset, progress=state['actual'])
            if 'remaining' in state:
                lot['remainingWafers'] = state['remaining']
            if state.get('recoverAt') is not None:
                machine = state['resumeMachine']
                lot.update(recoveryMachine=machine, recoveryAt=production['recoveries'][machine])
        if not route:
            lot['unscheduledReason'] = '路线缺失'
        elif any(not cp_eligible(lot['allowedTypes'], recipe, lot.get('recoveryMachine') if i == offset else None)
                 for i, (step, recipe, _) in enumerate(route) if i >= offset and step.startswith('CP')):
            lot['unscheduledReason'] = '缺少合规的 RUN 机台和针卡'
        elif not oven_available and any(op[0] == 'BAKE' for op in route[offset:]):
            lot['unscheduledReason'] = '缺少可用 BAKE 炉腔'
        ctx['lots'].append(lot)


def _operation_duration(lot, step, amount, index=None):
    if step.startswith('CP'):
        quantity = lot.get('remainingWafers', lot['wafer']) if index == lot.get('routeOffset', 0) else lot['wafer']
        return amount * MIN * quantity
    if step == 'BAKE':
        return (amount + 2) * HOUR
    if step == 'QTIME1':
        return amount * MIN
    raise ValueError('无效工序：' + step)


def _undominated_bake_ends(ctx, routes, grid):
    """Return BAKE cooling ends that can exceed the last lot and their maximum lag."""
    cooldown = grid.duration(COOLDOWN)
    result, lag = [], 0
    for lot in ctx['lots']:
        tail = 0
        for op in reversed(routes.get(lot['key'], ())):
            if tail >= cooldown:
                break
            if op.step == 'BAKE':
                result.append(op.end + cooldown)
                lag = max(lag, cooldown - tail)
            tail += grid.duration(_operation_duration(lot, op.step, op.minutes, op.op_index))
    return result, lag


def _time_domain(ctx, time_quantum_us=None, hint=None, cp_order_template=None, score_endpoints=()):
    data = ctx['data']
    instants = [ctx['start'], ctx['monthEnd']]
    instants.extend(lot['ready'] for lot in ctx['lots'])
    if production := ctx.get('production'):
        instants.extend([production['asOf'], *(value for value, _ in production['deadlines'].values())])
        instants.extend(value for window in reserve_windows(production['asOf'], ctx['monthEnd']) for value in window)
        instants.extend(lot['recoveryAt'] for lot in ctx['lots'] if 'recoveryAt' in lot)
    for resource in ctx['machines'] + ctx['chambers']:
        instants.extend(value for block in resource['_blocks'] for value in block)
    if production:
        instants.extend(value for row in ctx['pmRecords'] + ctx['borrows']
                        for window in row.get('_windows', ()) for value in window)
    for row in ([] if production else data.get('pm') or []):
        instants.extend((local_day(parse_date(row['early'])), local_day(parse_date(row['over'])) + DAY))
    for row in ([] if production else data.get('borrow') or []):
        if row.get('start'):
            begin = parse_date(row['start'])
            instants.extend((begin, begin + row['hours'] * HOUR))
        elif row.get('date'):
            day = local_day(parse_date(row['date']))
            instants.extend((day, day + 15 * HOUR + row['hours'] * HOUR))
    durations = [REFERENCE_MINUTES * MIN, HOUR]
    if production:
        durations.append(WEEKLY_RESERVE)
    durations.extend(row['hours'] * HOUR for rows in (data.get('pm') or [], data.get('borrow') or [])
                     for row in rows)
    card_durations = [value * MIN for value in (data.get('cardSetupMinutes') or {}).values()]
    durations.extend(card_durations)
    if 'temperatureSetupMinutes' in data:
        durations.append(data['temperatureSetupMinutes'] * MIN)
    durations.extend(op[2] * MIN for lot in ctx['lots'] for op in lot['ops']
                     if op[0].startswith('CP'))
    hint_instants = list(score_endpoints)
    if hint is not None:
        rows = [*hint.get('borrows', ()), *hint.get('pmRecords', ()),
                *hint.get('cpTasks', ()), *hint.get('batches', ())]
        rows.extend(task for lot in hint['lots'] for task in lot['routeTasks'])
        hint_instants.extend(row[field] for row in rows
                             for field in ('blockStart', 'start', 'end', 'release', 'processStart')
                             if isinstance(row.get(field), (int, float)) and isfinite(row[field]))
    if cp_order_template:
        hint_instants.extend(row['start'] for row in cp_order_template.values() if 'start' in row)
    grid = TimeGrid(ctx['start'], instants, durations + [
        _operation_duration(lot, step, amount, i)
        for lot in ctx['lots'] for i, (step, _, amount) in enumerate(lot['ops'])])
    grid.constant_quantum = grid.quantum
    grid.quantum = reduce(gcd, (_micros(value - grid.origin) for value in hint_instants), grid.quantum)
    if time_quantum_us is not None:
        if type(time_quantum_us) is not int or time_quantum_us <= 0:
            raise ValueError('指定时间刻度须为正整数微秒')
        grid.quantum = gcd(grid.quantum, time_quantum_us)
    # Any tasks beyond the final calendar obligation can be right-compacted in
    # a serial topological order. One maximal setup per CP and one full oven
    # occupancy per BAKE bound that tail while retaining the month boundary.
    setup_bound = REFERENCE_MINUTES * MIN + max(card_durations + [REFERENCE_MINUTES * MIN])
    serial = sum(grid.duration(_operation_duration(lot, step, amount, i)) +
                 (grid.duration(setup_bound) if step.startswith('CP') else
                  grid.duration(2 * HOUR) if step == 'BAKE' else 0)
                 for lot in ctx['lots'] for i, (step, _, amount) in enumerate(lot['ops']))
    return grid, max(grid.at(value) for value in instants) + serial


def _incumbent_borrow_intervals(ctx, model, routes, grid, hint):
    """Retain an accepted grace choice in a restricted neighborhood.

    A scheduled witness may move along with its borrow. The witness must be
    processing at the nominal start with at most two wafers left.
    """
    borrowed, choices = defaultdict(list), []
    if not hint:
        return borrowed, choices
    delayed = {record['id']: record['grace'] for record in hint['borrows'] if record.get('grace')}
    source_lots = observed_lots(ctx['data'])
    fixed_wip = {row['lotKey']: row for row in ctx['wip']}
    horizon = max((int(op.end.proto.domain[-1]) for route in routes.values() for op in route),
                  default=grid.at(ctx['monthEnd']))
    horizon += max([0] + [grid.duration(record['duration']) for record in ctx['borrows']])
    for record in ctx['borrows']:
        witness = delayed.get(record['id'])
        if witness is None:
            continue
        machine = ctx['machineMap'][record['eqp']]
        nominal, nominal_end = witness['nominalStart'], witness['nominalEnd']
        if record['req'].get('executed') or not ctx['options'].get('borrowTwoWaferGrace'):
            raise ValueError('热启动含当前配置不允许的借机例外')
        if record['status'] == 'on-time':
            if (record['start'], record['end']) != (nominal, nominal_end):
                raise ValueError('借机例外与名义预约不符')
            machine['reserved'].remove([nominal, nominal_end])
            machine['_blocks'].remove([nominal, nominal_end])
        elif not (record['status'] == 'cancel' and witness['evidenceSource'] == 'fixed-wip'):
            raise ValueError('借机例外缺少可核对的名义预约')
        if witness['evidenceSource'] == 'fixed-wip':
            key = witness['lotKey']
            task = observed_cp_task(fixed_wip[key], source_lots[key], ctx['data']['flows'])
            if not task or grace_evidence(record, task, nominal, nominal_end,
                                         task['start'], task['end']) != witness:
                raise ValueError('固定在制借机例外证据不符')
            start = grid.at(task['end'])
            machine['reserved'].append([witness['actualStart'], witness['actualEnd']])
            machine['_blocks'].append([witness['actualStart'], witness['actualEnd']])
        else:
            op = routes[witness['lotKey']][witness['opIndex']]
            task = next(task for task in hint['cpTasks'] if
                        (task['lotKey'], task['opIndex']) == (op.lot_key, op.op_index))
            if task['machine'] != machine['id'] or not op.step.startswith('CP'):
                raise ValueError('借机例外的纯加工证据与机台分配不符')
            model.add(op.start < grid.at(nominal))
            model.add(op.end > grid.at(nominal))
            model.add(op.end <= grid.at(nominal) + grid.duration(2 * op.minutes * MIN))
            start = op.end
            end = model.new_int_var(0, horizon, record['id'] + '_end')
            model.add_hint(end, grid.at(witness['actualEnd']))
            borrowed[machine['id']].append(model.new_interval_var(
                start, grid.duration(record['duration']), end, record['id']))
        choices.append((record, witness))
    return borrowed, choices


def _render_borrows(ctx, choices):
    scheduled = {(task['lotKey'], task['opIndex']): task
                 for machine in ctx['machines'] for task in machine['tasks']}
    for record, incumbent in choices:
        machine = ctx['machineMap'][record['eqp']]
        if incumbent['evidenceSource'] == 'fixed-wip':
            witness = incumbent
        else:
            task = scheduled[incumbent['lotKey'], incumbent['opIndex']]
            witness = grace_evidence(record, task, incumbent['nominalStart'], incumbent['nominalEnd'],
                                     task['start'], task['end'])
            if witness is None:
                raise ValueError('求解排程的借机例外缺少有效纯加工证据')
            occupied = [witness['actualStart'], witness['actualEnd']]
            machine['reserved'].append(occupied)
            machine['_blocks'].append(occupied)
        if record['status'] == 'cancel':
            machine['borrows'].append(record)
            machine['borrowMs'] += record['duration']
            record.pop('reason', None)
            record.pop('suggestion', None)
        record.update(start=witness['actualStart'], end=witness['actualEnd'], status='delayed',
                      delay=witness['actualStart'] - witness['nominalStart'], grace=witness,
                      reserved=True)
        machine['reserved'].sort()
        machine['_blocks'].sort()


def _monthly_indicator(model, reference, month_end, name, allow_negative=False):
    inside = model.new_bool_var(name)
    if allow_negative:
        after_start = model.new_bool_var(name + '_after_start')
        model.add(reference >= 0).only_enforce_if(after_start)
        model.add(reference < 0).only_enforce_if(~after_start)
        before_end = model.new_bool_var(name + '_before_end')
        model.add(reference < month_end).only_enforce_if(before_end)
        model.add(reference >= month_end).only_enforce_if(~before_end)
        model.add_min_equality(inside, [after_start, before_end])
    else:
        model.add(reference < month_end).only_enforce_if(inside)
        model.add(reference >= month_end).only_enforce_if(~inside)
    return inside


def _route_operations(model, ctx, grid, horizon, timing_windows=None, all_monthly=False):
    routes, monthly = {}, {}
    month_end = grid.at(ctx['monthEnd'])
    timing_windows = timing_windows or {}
    for lot in ctx['lots']:
        if lot.get('unscheduledReason'):
            if all_monthly:
                model.add(False)
            continue
        key = lot['key']
        previous = earliest = grid.at(lot['ready'])
        offset = lot.get('routeOffset', 0)
        remaining = list(enumerate(lot['ops'][offset:], offset))
        durations = [grid.duration(_operation_duration(lot, step, amount, index))
                     for index, (step, _, amount) in remaining]
        tail = sum(durations)
        route = []
        for (index, (step, recipe, amount)), duration in zip(remaining, durations):
            name = '%s_%d' % (key, index)
            tail -= duration
            if step != 'QTIME1':
                earliest = max(grid.at(ctx['production']['asOf']) if ctx.get('production') else 0, earliest)
            window = timing_windows.get((key, index), ())
            route_end = month_end - 1 if all_monthly else horizon
            latest_start = max(earliest, route_end - tail - duration)
            start_low, start_high = ((max(earliest, window[2]), min(latest_start, window[3]))
                                     if window else (earliest, latest_start))
            if start_low > start_high:
                model.add(False)
                start_high = start_low
            start = model.new_int_var(start_low, start_high, name + '_start')
            end = model.new_int_var(start_low + duration, start_high + duration, name + '_end')
            if not (step.startswith('CP') and ctx['data'].get('waferResume')):
                model.add(end == start + duration)
            if step.startswith('CP'):
                block_low, block_high = ((max(earliest, window[0]), min(start_high, window[1]))
                                         if window else (earliest, start_high))
                if block_low > block_high:
                    model.add(False)
                    block_high = block_low
                block = model.new_int_var(block_low, block_high, name + '_prep')
                model.add(block <= start)
                model.add(block >= previous)
            else:
                block = start
                if step == 'QTIME1':
                    model.add(start == previous)
                else:
                    model.add(start >= previous)
            route.append(Operation(key, index, lot['allowedTypes'], step, recipe, amount, block, start, end,
                                   wafers=lot.get('remainingWafers', lot['wafer']) if index == offset else lot['wafer'],
                                   recovery_machine=lot.get('recoveryMachine') if index == offset else None))
            previous, earliest = end, earliest + duration
        routes[key] = route
        if production := ctx.get('production'):
            cutoff, exclusive = production['deadlines'][key]
            model.add(previous <= grid.at(cutoff) - int(exclusive))
        monthly[key] = _monthly_indicator(model, previous, month_end, key + '_in_month',
                                          allow_negative=earliest < 0)
        if all_monthly:
            model.add(monthly[key] == 1)
    return routes, monthly


def _timing_windows(hint, movable, grid, hours, retimable=()):
    if hours is None:
        return None
    if isinstance(hours, bool) or not isfinite(hours) or hours <= 0 or hours != int(hours):
        raise ValueError('邻域时间窗须为正整数小时')
    radius = grid.duration(hours * HOUR)
    retained_radius = min(radius, grid.duration(12 * HOUR))
    limits = {}
    for lot in hint['lots']:
        for task in lot['routeTasks']:
            if task['step'] == 'QTIME1':
                continue
            key = lot['key'], task['opIndex']
            start = grid.at(task['start'])
            block = grid.at(task.get('blockStart', task['start']))
            slack = radius if key in movable else retained_radius if key in retimable else 0
            limits[key] = (block-slack, block+slack, start-slack, start+slack)
    return limits


def _intersect_timing_windows(left, right):
    windows = dict(left or {})
    for key, item in right.items():
        old = windows.get(key)
        windows[key] = item if old is None else (
            max(old[0], item[0]), min(old[1], item[1]),
            max(old[2], item[2]), min(old[3], item[3]))
    return windows


def _hint_timings(model, routes, monthly, grid, month_end, hint):
    for lot in hint['lots']:
        route = routes.get(lot['key'])
        if route is None:
            continue
        for operation, task in zip(route, lot['routeTasks']):
            if (operation.step, operation.recipe) != (task['step'], task['recipe']):
                raise ValueError('热启动排程路线与冻结输入不同')
            model.add_hint(operation.start, grid.at(task['start']))
            model.add_hint(operation.end, grid.at(task['end']))
            if operation.step.startswith('CP'):
                model.add_hint(operation.block_start, grid.at(task['blockStart']))
        if lot.get('complete') is not None and isfinite(lot['complete']):
            model.add_hint(monthly[lot['key']], int(grid.origin <= lot['complete'] < month_end))


def _add_cp_task(ctx, lot, op, selected, value, grid):
    machine = ctx['machineMap'][selected.machine]
    begin, start, end = (grid.absolute(value(var)) for var in (op.block_start, op.start, op.end))
    recipe_ms = grid.milliseconds(selected.recipe_prep_ticks)
    card_ms = grid.milliseconds(selected.card_prep_ticks)
    task = dict(kind='cp', lotId=lot['id'], lotKey=lot['key'], prod=lot['prod'],
                platform=lot['platform'], wafer=op.wafers if op.wafers is not None else lot['wafer'], step=op.step,
                recipe=op.recipe, timePerWafer=op.minutes, duration=end-start, setup=recipe_ms+card_ms,
                blockStart=begin, start=start, end=end, machine=machine['id'], eqp=machine['id'],
                type=machine['type'], card=selected.card, week=lot['week'], opIndex=op.op_index,
                setupCategory=selected.category, setupChanged=bool(recipe_ms+card_ms),
                fromRecipe=selected.from_recipe, fromCard=selected.from_card,
                recipePrepMs=recipe_ms, cardPrepMs=card_ms, temperature=temperature_code(op.recipe),
                changeoverOpportunity=None)
    pauses = sorted((grid.absolute(value(p.start)), grid.absolute(value(p.end)))
                    for p in op.pauses if value(p.active))
    if pauses:
        segments, previous = [], start
        for gap_start, gap_end in [*pauses, (end, end)]:
            if previous < gap_start:
                segments.append(dict(start=previous, end=gap_start,
                                     wafers=round((gap_start-previous) / (op.minutes * MIN))))
            previous = gap_end
        task['processingSegments'] = segments
        task['duration'] = sum(segment['end']-segment['start'] for segment in segments)
        machine['intervals'].extend([[begin if i == 0 else s['start'], s['end']]
                                     for i, s in enumerate(segments)])
    else:
        machine['intervals'].append([begin, end])
    machine['tasks'].append(task)
    machine['free'] = max(machine['free'], end)
    machine['prodMs'] += task['duration']
    machine['setupMs'] += task['setup']
    machine['setupCount'] += selected.from_card != selected.card
    lot['cpTasks'].append(task)
    lot['cpEnd'] = end
    return task


def _render(ctx, routes, cp, bake, solver, grid, phases, elapsed, grace, calendar):
    chamber_map = {chamber['id']: chamber for chamber in ctx['chambers']}
    lots = {lot['key']: lot for lot in ctx['lots']}
    bake_by_op = {}
    for index, record in enumerate(sorted(bake.extract(solver), key=lambda row: (
            row['start'], row['chamber'], row['members']))):
        batch_lots = [lots[key] for key, _ in record['members']]
        first = batch_lots[0]
        start, process_start, release, end = (grid.absolute(record[key]) for key in
                                               ('start', 'process_start', 'release', 'end'))
        batch = dict(kind='bake', id='B-' + pad(index + 1), recipe=record['recipe'],
                     temperature=int(record['recipe'].split('C')[0]), lots=batch_lots,
                     wafers=sum(lot['wafer'] for lot in batch_lots), duration=end-start,
                     processDuration=release-process_start, warmupHours=2, cooldownHours=2,
                     ready=ctx['start'], start=start, processStart=process_start, processEnd=release,
                     release=release, end=end, chamber=record['chamber'], eqp=record['eqp'],
                     week=first['week'], platform=first['platform'])
        chamber = chamber_map[record['chamber']]
        chamber['batches'].append(batch)
        chamber['prodMs'] += batch['duration']
        chamber['free'] = max(chamber['free'], end)
        ctx['batches'].append(batch)
        bake_by_op.update((member, batch) for member in record['members'])
    cards = {}
    for row in ctx['data'].get('recipes') or []:
        for card_id in row['cards']:
            card = cards.setdefault(card_id, dict(id=card_id, type='共享类型', free=ctx['start'],
                                                   tasks=[], busyMs=0, moves=0, recipes={}))
            card['recipes'][row['recipe']] = True
    ctx['cards'] = list(cards.values())
    for lot in ctx['lots']:
        route = routes.get(lot['key'], ())
        for op in route:
            if op.step.startswith('CP'):
                chosen = cp.selected(solver, op.lot_key, op.op_index)
                task = _add_cp_task(ctx, lot, op, chosen, solver.value, grid)
            elif op.step == 'BAKE':
                batch = bake_by_op[op.lot_key, op.op_index]
                task = dict(step='BAKE', recipe=op.recipe, start=batch['start'],
                            processStart=batch['processStart'], end=batch['release'],
                            resourceEnd=batch['end'], chamber=batch['chamber'],
                            batchId=batch['id'], opIndex=op.op_index)
                batch['ready'] = max(batch['ready'], lot['ready'])
                lot.update(bakeStart=batch['start'], bakeEnd=batch['release'],
                           bakeChamber=batch['chamber'], batchId=batch['id'])
                lot['bakeTasks'].append(batch['id'])
            else:
                task = dict(step=op.step, recipe=op.recipe, opIndex=op.op_index,
                            start=grid.absolute(solver.value(op.start)),
                            end=grid.absolute(solver.value(op.end)))
            lot['routeTasks'].append(task)
            lot['ready'] = task['end']
        if route or (lot.get('progress') and not lot.get('unscheduledReason')):
            lot['complete'] = lot['ready']
            lot['status'] = 'on-time' if lot['complete'] < ctx['monthEnd'] else 'late-month'
            lot['index'] = len(route)
    for machine in ctx['machines']:
        machine['tasks'].sort(key=lambda task: task['blockStart'])
        machine['intervals'].sort()
        if machine['tasks']:
            final = machine['tasks'][-1]
            machine.update(card=final['card'], lastKind='production', empty=False,
                           cardUpdatedAt=final['end'])
    if calendar is not None:
        calendar.render(solver)
    else:
        _render_borrows(ctx, grace)
    last = max([ctx['start']] + [lot['complete'] for lot in ctx['lots']
                                if isfinite(lot['complete'])] +
               [resource['free'] for resource in ctx['machines'] + ctx['chambers']])
    result = render_decoded_schedule(ctx, last, True)
    result['runMs'] = round(elapsed * 1000)
    result['optimization'] = dict(algorithm='cp-sat', objective='overall-mps', stages=phases,
                                  evaluations=0, totalDecodes=0)
    if production := ctx.get('production'):
        as_of = production['asOf']
        result['optimization']['objective'] = 'mps-due-then-changeovers-and-completion'
        through = min(as_of + 7 * DAY, ctx['monthEnd'])
        dispatch = [dict(lotKey=lot['key'], lotId=lot['id'], mesLotKey=lot['mesLotKey'], task=task)
                    for lot in result['lots'] for task in lot['routeTasks']
                    if as_of <= task.get('blockStart', task['start']) < through]
        dispatch.sort(key=lambda row: (row['task'].get('blockStart', row['task']['start']),
                                       row['lotKey'], row['task']['opIndex']))
        result['rollingPlan'] = dict(asOf=as_of, dispatchThrough=through, dispatch=dispatch,
                                     cancelledAppointments=ctx['cancelledAppointments'],
                                     emergency=production['emergency'],
                                     weeklyCapacity=weekly_capacity(result, as_of, production['recoveries']))
    result['changeovers']['inputSha256'] = input_fingerprint(ctx['data'])
    return result


class _FirstSolution(cp_model.CpSolverSolutionCallback):
    def __init__(self, name, progress, lazy_cp=None, stop_at_valid=False, prefer_links=False):
        super().__init__()
        self.name = name
        self.progress = progress
        self.first_wall = None
        self.lazy_cp = lazy_cp
        self.stop_at_valid = stop_at_valid
        self.prefer_links = prefer_links

    def on_solution_callback(self):
        if self.first_wall is None:
            self.first_wall = self.wall_time
            if self.progress is not None:
                self.progress(dict(event=('first-relaxation-solution' if self.lazy_cp else 'first-feasible'),
                                   objective=self.name,
                                   solverWallSeconds=self.first_wall))
        if self.lazy_cp is not None:
            missing = self.lazy_cp.missing_arcs(self)
            should_stop = not missing if self.prefer_links else self.stop_at_valid or bool(missing)
            if should_stop:
                self.stop_search()


class _ScheduleModel(cp_model.CpModel):
    def __init__(self, filter_hints=False):
        super().__init__()
        self.hint_seconds = 0.0
        self.filter_hints = filter_hints

    def add_hint(self, var, value):
        started = monotonic()
        if not self.filter_hints or any(low <= value <= high for low, high in zip(
                var.proto.domain[::2], var.proto.domain[1::2])):
            super().add_hint(var, value)
        self.hint_seconds += monotonic() - started


def _add_solution_hint(model, solver):
    model.clear_hints()
    solution = solver.response_proto.solution
    model.proto.solution_hint.vars.extend(range(len(solution)))
    model.proto.solution_hint.values.extend(solution)


def _solve_lazy_stage(model, solver, name, lazy_cp, progress, record_model_digest, stop_at_valid, save_refinements,
                      link_seconds, physical_arcs=False):
    deadline = monotonic() + solver.parameters.max_time_in_seconds
    rounds = []
    use_links = link_seconds is not None
    while True:
        round_budget = max(0.001, deadline - monotonic())
        if use_links:
            model.maximize(lazy_cp.active_link_count())
            round_budget = min(round_budget, link_seconds)
        solver.parameters.max_time_in_seconds = round_budget
        witness = _FirstSolution(name, progress, lazy_cp, stop_at_valid, prefer_links=use_links)
        model_digest = (sha256(model.proto.SerializeToString(deterministic=True)).hexdigest()
                        if record_model_digest else None)
        status = solver.solve(model, witness)
        missing = (lazy_cp.missing_arcs(solver) if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else [])
        result = dict(status=solver.status_name(status), wallSeconds=solver.wall_time, branches=solver.num_branches,
                      missingArcs=len(missing), linkedArcs=lazy_cp.linked_arcs, modelProtoSha256=model_digest)
        if use_links:
            result['searchObjective'] = 'linkedCpPredecessors'
            if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                result['activeLinks'] = solver.objective_value
        elif link_seconds is not None:
            result['searchObjective'] = 'feasibility'
        rounds.append(result)
        if progress is not None:
            progress(dict(result, event='relaxation-round', objective=name, round=len(rounds)))
        if status == cp_model.UNKNOWN and use_links and deadline - monotonic() >= 1:
            use_links = False
            model.clear_objective()
            continue
        if not missing:
            if link_seconds is not None and status == cp_model.OPTIMAL:
                status = cp_model.FEASIBLE
            return status, witness, rounds
        if monotonic() >= deadline and save_refinements is None:
            return cp_model.UNKNOWN, witness, rounds
        added = lazy_cp.refine(solver)
        physical_added, _ = lazy_cp.refine_physical_order(solver) if physical_arcs else (0, {})
        result.update(selectedArcRefinements=added, physicalArcRefinements=physical_added)
        if progress is not None:
            progress(dict(event='relaxation-refined', objective=name, round=len(rounds),
                          selectedArcs=added, physicalArcs=physical_added, linkedArcs=lazy_cp.linked_arcs))
        if save_refinements is not None:
            save_refinements(lazy_cp.refinement_snapshot())
        if monotonic() >= deadline:
            return cp_model.UNKNOWN, witness, rounds
        _add_solution_hint(model, solver)


def _solution_stages(model, objectives, deadline, workers, seed, progress, scope,
                     primary_upper, lightly_preprocess, challenge, all_monthly, record_model_digest, lazy_cp,
                     save_refinements, solver_presolve, single_objective, lazy_link_seconds, lazy_physical_arcs,
                     deterministic_time=None, objective_names=OBJECTIVES):
    first_index = objective_names.index(challenge) if challenge else 0
    stages, best, proven_prefix = [], None, first_index == 0
    if lightly_preprocess and not challenge and not all_monthly and lazy_cp is None and not single_objective:
        model.maximize(objectives[0])
        available = deadline - monotonic()
        if available > 3:
            validator = cp_model.CpSolver()
            validator.parameters.num_workers = 1
            validator.parameters.cp_model_presolve = True
            validator.parameters.symmetry_level = 0
            validator.parameters.fix_variables_to_their_hinted_value = True
            validator.parameters.max_time_in_seconds = min(20, available * 0.30)
            validated_at = monotonic()
            status = validator.solve(model)
            record = dict(objective='incumbentValidation', status=validator.status_name(status),
                          wallSeconds=monotonic()-validated_at, solverWallSeconds=validator.wall_time,
                          budgetSeconds=validator.parameters.max_time_in_seconds, bound=None,
                          boundScope='complete-model-with-hinted-values-fixed')
            if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                best = validator
                record['value'] = best.value(objectives[0])
                _add_solution_hint(model, validator)
            stages.append(record)
            if progress is not None:
                progress(dict(record, event='stage'))
    fractions = {'completedWafers': (0.52, 0.20, 0.12, 0.09, 0.07),
                 'monthlyChangeovers': ((0.65, 0.22, 0.13) if len(objective_names) == 3
                                        else (0.55, 0.19, 0.19, 0.07) if 'waferPauses' in objective_names
                                        else (0.50, 0.27, 0.15, 0.08)),
                 'interruptedTransfers': (0.40, 0.28, 0.17, 0.10, 0.05)}[objective_names[0]]
    last_index = first_index + 1 if single_objective else len(objective_names)
    for index in range(first_index, last_index):
        name, expression = objective_names[index], objectives[index]
        if deterministic_time is None:
            available = deadline - monotonic()
            if available <= 0:
                break
        maximize = name == 'completedWafers'
        if maximize:
            model.maximize(expression)
        else:
            if deterministic_time is not None and best is not None:
                model.add(expression <= best.value(expression))
            model.minimize(expression)
        model_digest = None
        if record_model_digest and lazy_cp is None:
            model_digest = sha256(model.proto.SerializeToString(deterministic=True)).hexdigest()
            if deterministic_time is None:
                available = deadline - monotonic()
                if available <= 0:
                    break
        solver = cp_model.CpSolver()
        if deterministic_time is None:
            stage_budget = (
                available if (challenge or all_monthly or single_objective) and index == first_index
                else available * fractions[index] / sum(fractions[index:]))
            solver.parameters.max_time_in_seconds = stage_budget
        else:
            # Keep phase allocations independent of model build time and machine load.
            stage_budget = deterministic_time * fractions[index]
            solver.parameters.max_deterministic_time = stage_budget
        solver.parameters.num_workers = workers
        solver.parameters.random_seed = seed
        if all_monthly and index == first_index and model.proto.solution_hint.vars and solver_presolve != 'light':
            # The incumbent can be missing only a few on-time Lots.
            # Give CP-SAT a repair attempt before unrestricted search.
            solver.parameters.repair_hint = True
            solver.parameters.hint_conflict_limit = 5000
        if solver_presolve is False or (solver_presolve is None and lightly_preprocess):
            # Avoid expanding the large predecessor-domain arrays during
            # presolve before CP-SAT has a chance to register the warm start.
            solver.parameters.cp_model_presolve = False
            solver.parameters.symmetry_level = 0
            solver.parameters.linearization_level = 0
        elif solver_presolve == 'light':
            solver.parameters.max_presolve_iterations = 1
            solver.parameters.cp_model_probing_level = 0
            solver.parameters.symmetry_level = 0
        started = monotonic()
        rounds = None
        if lazy_cp is None:
            witness = _FirstSolution(name, progress)
            status = solver.solve(model, witness)
        else:
            status, witness, rounds = _solve_lazy_stage(model, solver, name, lazy_cp, progress,
                                                        record_model_digest, name == challenge, save_refinements,
                                                        lazy_link_seconds, lazy_physical_arcs)
            model_digest = rounds[-1]['modelProtoSha256']
        row = dict(objective=name, status=solver.status_name(status), wallSeconds=monotonic()-started,
                   solverWallSeconds=(solver.wall_time if rounds is None else sum(r['wallSeconds'] for r in rounds)),
                   branches=(solver.num_branches if rounds is None else sum(r['branches'] for r in rounds)),
                   previousObjectivesProven=proven_prefix,
                   boundScope=scope, firstFeasibleSeconds=(witness.first_wall if rounds is None else None),
                   solverPresolve=solver.parameters.cp_model_presolve, solutionInfo=solver.solution_info())
        if deterministic_time is None:
            row['budgetSeconds'] = stage_budget
        else:
            row.update(deterministicBudget=stage_budget, deterministicTime=solver.response_proto.deterministic_time)
        if solver_presolve == 'light':
            row['presolveMode'] = 'light'
        if rounds is not None:
            row.update(relaxationRounds=rounds, linkedCpArcs=lazy_cp.linked_arcs)
            if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                row['firstFeasibleSeconds'] = row['wallSeconds']
        if lazy_link_seconds is not None:
            row['searchObjectives'] = list(dict.fromkeys(round_result['searchObjective'] for round_result in rounds))
        if solver.parameters.repair_hint:
            row['hintRepairConflicts'] = solver.parameters.hint_conflict_limit
        if model_digest is not None:
            row['modelProtoSha256'] = model_digest
        if maximize:
            row['calendarFreeUpperBound'] = primary_upper
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            best = solver
            achieved = solver.value(expression)
            bound = solver.best_objective_bound
            if lazy_link_seconds is not None or (maximize and bound < achieved) or (not maximize and bound > achieved):
                bound = None
            row.update(value=achieved, bound=bound)
            model.add(expression == achieved)
            proven_prefix = proven_prefix and status == cp_model.OPTIMAL
            _add_solution_hint(model, solver)
        elif status == cp_model.UNKNOWN:
            # The CP-SAT UNKNOWN response can contain the default bound 0
            # without having initialized the search. Expose no bound then.
            row['bound'] = None
            if best is not None:
                model.add(expression == best.value(expression))
                proven_prefix = False
        else:
            row['detail'] = solver.solution_info()
        stages.append(row)
        if progress is not None:
            progress(dict(row, event='stage'))
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.UNKNOWN) or best is None:
            break
    return best, stages


def _rank_targets(score, grid):
    return int(score[0]), -int(score[1]), -int(score[2]), grid.at(-score[3]), grid.at(-score[4])


def _donor_release_impacts(ctx, template):
    block_starts = {(row['lotKey'], row['opIndex']): row['blockStart'] for row in template['cpTasks']}
    impacted = []
    for lot in ctx['lots']:
        earliest, delay = lot['ready'], 0
        for index, (step, _, amount) in enumerate(lot['ops']):
            if step != 'QTIME1':
                earliest = max(earliest, ctx['start'])
            if step.startswith('CP') and (lot['key'], index) in block_starts:
                delay = max(delay, earliest - block_starts[lot['key'], index])
            earliest += _operation_duration(lot, step, amount)
        if delay:
            impacted.append((-delay, lot['key']))
    return [key for _, key in sorted(impacted)]


def _lock_template_times(model, routes, retained, grid):
    for (key, index), task in retained.items():
        route = routes.get(key, ())
        if not 0 <= index < len(route):
            raise ValueError('目标前缀引用未知工序')
        op = route[index]
        if (op.step, op.recipe) != (task['step'], task['recipe']):
            raise ValueError('目标前缀工艺与冻结路线不符')
        model.add(op.start == grid.at(task['start']))
        model.add(op.end == grid.at(task['end']))
        if op.step.startswith('CP'):
            model.add(op.block_start == grid.at(task['blockStart']))


def _require_group_moves(model, cp, machines, group, minimum):
    if not minimum:
        return
    if type(minimum) is not int or minimum < 0:
        raise ValueError('指定的机群最少转移数须为非负整数')
    by_type = defaultdict(list)
    for index, machine in enumerate(machines):
        by_type[machine['type']].append(index)
    transfers = defaultdict(list)
    for key, direction in group.directions.items():
        assignment = cp.machine_assignment(*key)
        destinations = by_type[direction[1]]
        if isinstance(assignment, int):
            transfers[direction].append(int(assignment in destinations))
            continue
        moved = model.new_bool_var('selected_group_move')
        domain = cp_model.Domain.from_values(destinations)
        model.add_linear_expression_in_domain(assignment, domain).only_enforce_if(moved)
        model.add_linear_expression_in_domain(assignment, domain.complement()).only_enforce_if(~moved)
        model.add_hint(moved, 0)
        transfers[direction].append(moved)
    if len(transfers) != 2:
        model.add(False)
    for direction in transfers.values():
        model.add(sum(direction) >= minimum)


def _incumbent_floor(model, objectives, limits):
    tied = []
    for index, (expression, target) in enumerate(zip(objectives, limits)):
        floor = model.add(expression >= target if index == 0 else expression <= target)
        if tied:
            floor.only_enforce_if(tied)
        if index == len(objectives) - 1:
            break
        equal = model.new_bool_var('incumbent_tie_%d' % index)
        model.add(expression == target).only_enforce_if(equal)
        model.add(expression != target).only_enforce_if(~equal)
        tied.append(equal)
        model.add_hint(equal, 1)


def solve_exact(data, options=None, *, wall_seconds=None, workers=1, hint=None, mode='full',
                progress=None, neighborhood_size=6, neighborhood_offset=0,
                neighborhood_window_hours=None, strict_improve=None, required_monthly_lots=(),
                time_quantum_us=None, group_neighborhood=None,
                neighborhood_flexible_calendar=False, all_monthly=False,
                neighborhood_fill_on_time=False, cp_order_template=None,
                partition=(), capacity_cut_mode='none', record_model_digest=False, cp_encoding='explicit',
                cp_refinements=(), save_refinements=None, solver_presolve=None, bake_encoding='explicit',
                compact_cards=False, strict_reference=None, lazy_link_seconds=None,
                resource_order_template=None, neighborhood_selection=None, primary_only=False, lot_symmetry=False,
                release_order_symmetry=False,
                lazy_physical_arcs=False, fixed_template_operations=(), template_suffix_start_floor=None,
                monthly_changeover_cap=None, monthly_type_regions=(), monthly_type_card_capacity=False,
                monthly_type_prefix_idle=None, monthly_type_grid_prefix=False, monthly_type_calendar_propagation=False,
                monthly_type_owner_separation=None, monthly_type_owner_chain=None, monthly_type_propagate_owner_mounts=False,
                profile_owner_hints=None, cp_reorder_machines=(), deterministic_time=None, production_rules=False):
    """Build, solve and render. The caller supplies any incumbent without decoding it here."""
    started = monotonic()
    deadline = None
    fixed_order = mode in ('fixed-order', 'fixed-order-calendar')
    fixed = fixed_order or mode == 'fixed-assignments'
    restricted = fixed or mode == 'neighborhood'
    if mode not in MODES or (restricted and hint is None):
        raise ValueError('无效求解模式，限制模式需要同一冻结输入的已验收排程')
    if strict_improve is not None and (strict_improve not in OBJECTIVES or (hint is None and strict_reference is None)):
        raise ValueError('严格改进检验需要已有排程及有效的目标层级')
    if strict_reference is not None and strict_improve is None:
        raise ValueError('严格改进基准须指定目标层级')
    if primary_only and strict_improve not in (None, OBJECTIVES[0]):
        raise ValueError('仅求主目标时不能检验其他评分层级')
    if monthly_changeover_cap is not None and (type(monthly_changeover_cap) is not int or monthly_changeover_cap < 0
            or mode != 'full' or not all_monthly or strict_improve is not None or primary_only):
        raise ValueError('月内换线上限要求完整全月模型、非负整数门槛和单独的换线挑战')
    capped_goal = OBJECTIVES[1] if monthly_changeover_cap is not None else None
    monthly_type_regions = tuple(tuple(region) for region in monthly_type_regions)
    if monthly_type_prefix_idle is not None:
        if len(monthly_type_prefix_idle) != 2:
            raise ValueError('初态空闲容量筛选需要指定机型和配方')
        monthly_type_card_capacity = True
    if monthly_type_owner_separation is not None:
        if len(monthly_type_owner_separation) != 4:
            raise ValueError('分机容量筛选需要指定机型及三个配方')
        monthly_type_calendar_propagation = True
    if monthly_type_owner_chain is not None and (len(monthly_type_owner_chain) != 6 or not monthly_type_owner_separation):
        raise ValueError('配方链筛选需要已启用的独立分机容量证明及机型和五个配方')
    if monthly_type_propagate_owner_mounts and not monthly_type_owner_separation:
        raise ValueError('装卡容量传播需要已启用的独立分机容量证明')
    monthly_type_card_capacity = monthly_type_card_capacity or monthly_type_grid_prefix or monthly_type_calendar_propagation
    if monthly_type_regions and (not capped_goal or len(monthly_type_regions) != 2):
        raise ValueError('配方机型容量筛选需要完整全月换线门槛及两个区域')
    if monthly_type_card_capacity and not monthly_type_regions:
        raise ValueError('机型针卡容量筛选需要两个机型容量区域')
    if profile_owner_hints is not None and not monthly_type_regions:
        raise ValueError('机型实体机提示需要完整的联合机型覆盖')
    if cp_order_template and not fixed_order:
        raise ValueError('CP 次序候选只适用于固定顺序模式')
    cp_reorder_machines = tuple(dict.fromkeys(cp_reorder_machines))
    if cp_reorder_machines and (mode != 'fixed-order-calendar' or not all_monthly
                                or cp_order_template or resource_order_template is not None):
        raise ValueError('按机台开放 CP 次序需要全月完工、原排程及活动日历固定顺序模式')
    if resource_order_template is not None and (cp_order_template or group_neighborhood
            or not (mode == 'fixed-order-calendar' or (mode == 'neighborhood' and neighborhood_flexible_calendar))):
        raise ValueError('资源模板须使用固定顺序或定向邻域的活动日历模式')
    retained_keys = set(fixed_template_operations)
    if retained_keys and resource_order_template is None:
        raise ValueError('固定模板前缀时刻需要完整的资源顺序模板')
    if template_suffix_start_floor is not None and (
            resource_order_template is None or mode != 'fixed-order-calendar'
            or type(template_suffix_start_floor) not in (int, float) or not isfinite(template_suffix_start_floor)):
        raise ValueError('模板后缀起点须为活动日历固定顺序模式下的有限时刻')
    if partition and (mode != 'full' or not (all_monthly or strict_improve)):
        raise ValueError('证明分支只适用于全量完工或严格改进的完整模型')
    partition_choices = [parse_branch(branch) for branch in partition]
    type_decisions = [(decision, positive) for decision, positive in partition_choices if decision['kind'] == TYPE_BRANCH]
    if type_decisions and not monthly_type_regions:
        raise ValueError('配方机型证明分支需要完整的联合机型筛选')
    if (lot_symmetry or release_order_symmetry) and (
            mode != 'full' or any(decision['kind'] not in IDENTITY_FREE_BRANCHES for decision, _ in partition_choices)
            or required_monthly_lots or resource_order_template is not None):
        raise ValueError('同类 Lot 次序只适用于没有指定 Lot 或身份分支的完整根模型')
    if capacity_cut_mode not in ('none', 'processing', 'setup'):
        raise ValueError('无效的机群工作量约束选项')
    if cp_encoding not in ('explicit', 'lazy', 'sorted') or (cp_encoding == 'lazy' and (
            mode not in ('full', 'neighborhood') or not (all_monthly or strict_improve))):
        raise ValueError('按需加载 CP 前驱适用于完整或邻域模型的全月或严格改进求解')
    if cp_encoding == 'sorted' and mode != 'full':
        raise ValueError('CP 物理排序只适用于完整模型')
    if cp_encoding == 'lazy' and capacity_cut_mode != 'none' and not all_monthly:
        raise ValueError('按需加载模型的机群工作量约束要求完整全月求解')
    if (cp_refinements or save_refinements is not None) and cp_encoding != 'lazy':
        raise ValueError('CP 前驱补边档案只适用于按需加载模型')
    if lazy_link_seconds is not None and (cp_encoding != 'lazy' or not isfinite(lazy_link_seconds)
            or lazy_link_seconds <= 0):
        raise ValueError('前驱链接搜索需要按需前驱模式及正的单轮预算')
    if lazy_physical_arcs and cp_encoding != 'lazy':
        raise ValueError('按实际机台顺序补边需要按需前驱模式')
    if solver_presolve is not None and type(solver_presolve) is not bool and solver_presolve != 'light':
        raise ValueError('无效的求解器预处理选项')
    if bake_encoding not in ('explicit', 'pooled', 'sorted') or (bake_encoding != 'explicit' and mode != 'full'):
        raise ValueError('同质炉腔池只适用于完整模型')
    if (neighborhood_window_hours is not None or group_neighborhood is not None
            or neighborhood_flexible_calendar or neighborhood_fill_on_time) and mode != 'neighborhood':
        raise ValueError('工序时间窗和机群改派只适用于精确邻域')
    if neighborhood_selection is not None and (mode != 'neighborhood' or not neighborhood_flexible_calendar
            or group_neighborhood is not None):
        raise ValueError('显式工序或预约选择须使用活动日历邻域')
    selection = parse_neighborhood_selection(neighborhood_selection) if neighborhood_selection is not None else {}
    budget = wall_seconds if deterministic_time is None else deterministic_time
    if budget is None or not isfinite(budget) or budget <= 0 or workers < 1:
        raise ValueError('求解预算与工作线程数必须为正')
    if deterministic_time is None:
        deadline = started + wall_seconds - min(2, wall_seconds * 0.02)
    elif (wall_seconds is not None or workers != 1 or mode != 'full' or (hint is not None and not production_rules)
          or cp_encoding == 'lazy' or strict_improve or all_monthly or primary_only or compact_cards
          or monthly_changeover_cap is not None):
        raise ValueError('确定性预算须使用单线程完整模型及五项目标')
    options = dict(options or {}, strategy='attainment', optimizationObjective='overall-mps')
    data = normalize_platforms(data)
    if 'temperatureSetupMinutes' in data and cp_encoding != 'explicit':
        raise ValueError('X1/X2 温度切换总分钟数需要 explicit CP 编码')
    if data.get('bakeBatchWaferLimit') is not None and bake_encoding != 'explicit':
        raise ValueError('BAKE 单批片数上限需要 explicit BAKE 编码')
    if data.get('physicalCardCapacity') and cp_encoding != 'explicit':
        raise ValueError('物理针卡互斥需要 explicit CP 编码')
    strict_month = data.get('strictMonthlyCompletion', False)
    if strict_month and not production_rules:
        raise ValueError('禁止跨月的生产排程需要启用滚动生产约束')
    wafer_resume = data.get('waferResume', False)
    if wafer_resume and (not strict_month or cp_encoding != 'explicit' or mode != 'full'):
        raise ValueError('按片续做用于完整的严格月内生产求解')
    data['_uniformChangeover'] = True
    production = None
    if production_rules:
        if (deterministic_time is None and not wafer_resume) or cp_encoding != 'explicit':
            raise ValueError('生产滚动排程需要确定性完整模型')
        data, production = prepare_production(data)
        data['_rollingChangeovers'] = True
    data['wip'] = resolve_wip(data)
    fingerprint = input_fingerprint(data)
    if hint is not None and hint.get('changeovers', {}).get('inputSha256') != fingerprint:
        raise ValueError('热启动排程的冻结输入指纹不符')
    if strict_reference is not None and strict_reference.get('changeovers', {}).get('inputSha256') != fingerprint:
        raise ValueError('严格改进基准的冻结输入指纹不符')
    challenge_rank = overall_objective(strict_reference if strict_reference is not None else hint) if strict_improve else None
    resource_hint = hint
    if resource_order_template is not None:
        for name, row_keys in (('cpTasks', ('lotKey', 'opIndex')), ('lots', ('key',))):
            target = {tuple(row[key] for key in row_keys) for row in hint[name]}
            source = [tuple(row[key] for key in row_keys) for row in resource_order_template[name]]
            if len(source) != len(target) or set(source) != target:
                raise ValueError('资源模板与目标输入的工序或 Lot 行不一致')
        resource_hint = resource_order_template
    if cp_order_template:
        keys = {(task['lotKey'], task['opIndex']) for task in hint['cpTasks']}
        if cp_order_template.keys() - keys or any(
                set(row) - {'machine', 'card', 'start'} for row in cp_order_template.values()):
            raise ValueError('CP 次序候选包含未知工序或字段')
        if any(type(row['start']) not in (int, float) or not isfinite(row['start'])
               for row in cp_order_template.values() if 'start' in row):
            raise ValueError('CP 次序候选时刻须为有限的毫秒数')
        if mode == 'fixed-order':
            for record in hint['borrows']:
                grace = record.get('grace')
                if grace and grace.get('evidenceSource') == 'scheduled-cp':
                    template = cp_order_template.get((grace['lotKey'], grace['opIndex']), {})
                    if template.get('machine', record['eqp']) != record['eqp']:
                        raise ValueError('锁定日历时，次序候选须保留借机例外的证据机台')
        resource_hint = dict(hint, cpTasks=[
            dict(task, **cp_order_template.get((task['lotKey'], task['opIndex']), {}))
            for task in hint['cpTasks']])
    ctx = _production_calendar(data, options, production)
    if options.get('borrowTwoWaferGrace', data.get('borrowTwoWaferGrace', False)):
        options['borrowTwoWaferGrace'] = True
    _load_lots(ctx)
    lot_classes = equivalent_lot_classes(ctx) if lot_symmetry else ()
    release_classes = release_order_classes(ctx) if release_order_symmetry else ()
    release_labels = tuple(tuple(key for bucket in group for key in bucket) for group in release_classes)
    release_members = {key for group in release_labels for key in group}
    lot_classes = tuple(group for group in lot_classes if group[0] not in release_members)
    if lot_classes or release_labels:
        hint = canonical_lot_hint(hint, (*lot_classes, *release_labels))
        resource_hint = hint
    cp_data, cp_hint, card_stats = data, resource_hint, None
    if compact_cards:
        goal = strict_improve or capped_goal
        fixed_wafers = (challenge_rank[0] if challenge_rank is not None else
                        int(sum(lot['wafer'] for lot in ctx['lots'])) if capped_goal else None)
        reduction = build_card_dominance(
            data, mode=mode, objective=goal or OBJECTIVES[0], strict_improve=goal,
            fixed_wafers=fixed_wafers, partition=partition)
        cp_data = dict(data, recipes=[dict(row, cards=reduction.cards_by_recipe[row['recipe']])
                                      for row in data.get('recipes', ())])
        if cp_hint is not None:
            cp_hint = dict(cp_hint, cpTasks=[dict(task, card=reduction.map_card(task['card']))
                                           for task in cp_hint['cpTasks']])
        card_stats = dict(candidateModels=len({card for cards in reduction.cards_by_recipe.values() for card in cards}),
                          removedModels=len(reduction.removed_cards), sourceAnchors=len(reduction.anchors))
    endpoints = (-challenge_rank[3], -challenge_rank[4]) if challenge_rank is not None else ()
    if template_suffix_start_floor is not None:
        endpoints += (template_suffix_start_floor,)
    retained = {}
    if retained_keys:
        retained = {(lot['key'], task['opIndex']): task for lot in hint['lots'] for task in lot['routeTasks']
                    if (lot['key'], task['opIndex']) in retained_keys}
        if set(retained) != retained_keys:
            raise ValueError('目标前缀时刻缺少已验收参考工序')
        endpoints += tuple(task[field] for task in retained.values()
                           for field in ('start', 'end', 'blockStart') if field in task)
    timing_hint = resource_hint if resource_order_template is not None else hint
    grid, horizon = _time_domain(ctx, time_quantum_us, timing_hint, cp_order_template, endpoints)
    clock_thresholds = [decision['timestampMs'] for decision, _ in partition_choices
                        if decision['kind'] == 'cp-start-before']
    if strict_improve in OBJECTIVES[3:]:
        clock_thresholds.extend(endpoints[:OBJECTIVES.index(strict_improve) - 2])
    anchor_quantum = reduce(gcd, (_micros(value - grid.origin) for value in clock_thresholds), grid.constant_quantum)
    model = _ScheduleModel(filter_hints=all_monthly)
    cp_movable, bake_movable, windows, group = None, None, None, None
    retimable, group_minimum = set(), 0
    release_impacts = (_donor_release_impacts(ctx, resource_order_template)
                       if resource_order_template is not None else [])
    if mode == 'neighborhood':
        focus = list(required_monthly_lots)
        focus.extend(release_impacts[neighborhood_offset:neighborhood_offset + neighborhood_size])
        group_receivers = False
        if group_neighborhood is not None:
            group_neighborhood = dict(group_neighborhood)
            group_receivers = group_neighborhood.pop('include_receivers', False)
            group_minimum = group_neighborhood.pop('minimum_moves', 0)
            group = directional_group_neighborhood(
                data, hint, offset=neighborhood_offset,
                target_count=neighborhood_size, **group_neighborhood)
            focus.extend(group.target_lots)
        cp_movable, bake_movable = neighborhood_operations(
            timing_hint, neighborhood_size, neighborhood_offset, focus, neighborhood_fill_on_time)
        cp_movable = selection.get('cp', cp_movable)
        bake_movable = selection.get('bake', bake_movable)
        if group is not None:
            cp_movable |= group.cp_keys
            retimable = group_retiming_operations(hint, group, cp_movable, group_receivers)
        windows = _timing_windows(timing_hint, cp_movable | bake_movable, grid, neighborhood_window_hours,
                                  retimable)
    has_neighborhood_windows = windows is not None
    mandatory_monthly = set(required_monthly_lots)
    mandatory_monthly.update(decision['lotKey'] for decision, positive in partition_choices
                             if positive and decision['kind'] == 'lot-in-month')
    route_bounds = (derive_monthly_route_bounds(ctx, grid, None if all_monthly else mandatory_monthly)
                    if all_monthly or mandatory_monthly else None)
    if route_bounds is not None:
        windows = _intersect_timing_windows(windows, route_bounds.timing_windows)
        if route_bounds.infeasible_lots:
            model.add(False)
    routes, monthly = _route_operations(model, ctx, grid, horizon, windows, all_monthly or strict_month)
    if production and len(routes) != len(data['lots']):
        model.add(False)
    _lock_template_times(model, routes, retained, grid)
    symmetry_rows = add_lot_ordering(model, routes, lot_classes)
    release_order_rows = add_release_ordering(model, routes, release_classes)
    for key in dict.fromkeys(required_monthly_lots):
        if key not in monthly:
            raise ValueError('指定 Lot 缺少可排的完整路线：' + key)
        model.add(monthly[key] == 1)
    cp_ops, bake_ops = [], []
    for route in routes.values():
        cp_ops.extend(op for op in route if op.step.startswith('CP'))
        bake_ops.extend(op for op in route if op.step == 'BAKE')
    if template_suffix_start_floor is not None:
        suffix_floor = grid.at(template_suffix_start_floor)
        for operation in (*cp_ops, *bake_ops):
            if (operation.lot_key, operation.op_index) not in retained_keys:
                model.add(operation.block_start >= suffix_floor)
    calendar, bake_intervals, grace = None, None, []
    appointment_scope = None
    if selection.keys() & {'pmIds', 'borrowIds', 'allowBorrowGrace'}:
        appointment_scope = AppointmentScope(
            movable_pm=selection.get('pmIds', frozenset(row['id'] for row in ctx['pmRecords'])),
            movable_borrows=selection.get('borrowIds', frozenset(row['id'] for row in ctx['borrows'])),
            reference=hint, allow_grace=selection.get('allowBorrowGrace', True))
    if mode in ('full', 'fixed-order-calendar') or neighborhood_flexible_calendar:
        fixed_cp_machines = ({(task['lotKey'], task['opIndex']): task['machine']
                              for task in resource_hint['cpTasks']} if fixed else None)
        calendar = add_flexible_calendars(ctx, model, routes, grid, horizon, timing_hint,
                                          fixed_cp_machines=fixed_cp_machines, appointment_scope=appointment_scope)
        calendar_intervals = calendar.cp_intervals
        bake_intervals = calendar.bake_intervals
    else:
        calendar_intervals, grace = _incumbent_borrow_intervals(
            ctx, model, routes, grid, hint if restricted else None)
    case_seconds = monotonic() - started
    lazy_cp, cp_sorting = None, None
    cp_load = None
    type_cover, cover, installed = None, None, None
    domains = cp_machine_domains(partition_choices, (m['id'] for m in ctx['machines'])) if cp_encoding == 'lazy' else {}
    if monthly_type_regions:
        from exact_type_profile import (add_monthly_type_profiles, machines_for_type_profiles, partition_type_cover,
                                        prune_typed_card_profiles, replay_full_delivery_type_cover)

        complete_cover, installed = replay_full_delivery_type_cover(data, ctx['machines'], monthly_changeover_cap,
                                                                    monthly_type_regions)
        cover = partition_type_cover(complete_cover, type_decisions)
        card_capacity = None
        if monthly_type_card_capacity:
            cover, card_capacity = prune_typed_card_profiles(data, complete_cover, cover,
                                                            prefix_idle_anchor=monthly_type_prefix_idle,
                                                            grid_prefix=monthly_type_grid_prefix,
                                                            calendar_propagation=monthly_type_calendar_propagation,
                                                            owner_separation=monthly_type_owner_separation,
                                                            owner_chain=monthly_type_owner_chain,
                                                            propagate_owner_mounts=monthly_type_propagate_owner_mounts)
        owner_hints = ()
        if profile_owner_hints is not None:
            from exact_joint_profile_identity import require_joint_profile

            if (not isinstance(profile_owner_hints, dict)
                    or not isinstance(profile_owner_hints.get('suggestedOwners'), list) or installed is None):
                raise ValueError('机型实体机提示需要饱和覆盖与可复算的候选列表')
            require_joint_profile(cover, profile_owner_hints.get('profile'))
            owner_hints = profile_owner_hints['suggestedOwners']
        type_cover = {'status': cover['status'], 'capacityMs': cover['regionCapacityUpperMs'],
                      'baseIntroductions': cover['baseIntroductions'], 'jointStatus': cover.get('jointStatus'),
                      'jointProfilesBeforePartition': cover.get('partitionJointProfilesBefore'),
                      'typedCardCapacity': card_capacity}
        if cover['status'] == 'COMPLETE':
            type_cover.update(cover['counts'])
            if not cover['hasRelaxedCover']:
                model.add(False)
            elif cp_encoding == 'lazy':
                eligible = machines_for_type_profiles(cp_ops, ctx['machines'], cover['typeOrder'],
                                                     cover['supportedTypeMasks'], installed)
                calendar_domains = cover.get('calendarMachineDomains', {})
                domains = {key: allowed & domains.get(key, allowed) & calendar_domains.get(key, allowed)
                           for key, allowed in eligible.items()}
                type_cover['earlyMachineDomainRows'] = len(domains)
    if cp_encoding == 'sorted' or (all_monthly and mode == 'full' and capacity_cut_mode != 'none'):
        quantities = {lot['key']: lot['wafer'] for lot in ctx['lots']}
        cp_load = {(op.lot_key, op.op_index): grid.duration(op.minutes * MIN * quantities[op.lot_key]) for op in cp_ops}
    if cp_encoding == 'lazy':
        if cp_movable is not None and selection.get('cpMachines'):
            movable_machines = selection['cpMachines']
            if movable_machines - {machine['id'] for machine in ctx['machines']}:
                raise ValueError('CP neighborhood contains an unknown destination machine')
            domains.update({key: movable_machines for key in cp_movable})
        cp = lazy_cp = add_lazy_cp_resources(
            model, cp_ops, ctx['machines'], cp_data, grid.at, grid.duration, grid.at(ctx['monthEnd']),
            hint=cp_hint, calendar_intervals=calendar_intervals, lazy_uniqueness=True,
            all_operations_monthly=all_monthly and capacity_cut_mode != 'none',
            machine_domains=domains, movable_keys=cp_movable)
        lazy_cp.replay_refinements(cp_refinements)
    elif cp_encoding == 'sorted':
        cp = add_sorted_cp_resources(model, cp_ops, ctx['machines'], cp_data, grid.at, grid.duration,
                                     grid.at(ctx['monthEnd']), processing_ticks=cp_load, hint=cp_hint,
                                     calendar_intervals=calendar_intervals)
        cp_sorting = dict(comparators=cp.comparators, wireMode=cp.wire_mode)
    else:
        cp = add_cp_resources(model, cp_ops, ctx['machines'], cp_data, grid.at, grid.duration,
                              grid.at(ctx['monthEnd']), hint=cp_hint,
                              lock_incumbent_assignments=fixed,
                              lock_incumbent_order=fixed_order,
                              calendar_intervals={} if wafer_resume else calendar_intervals, movable_keys=cp_movable,
                              reorder_machines=cp_reorder_machines, movable_machines=selection.get('cpMachines'))
    if calendar is not None:
        calendar.bind_cp(cp)
    wafer_pauses = add_wafer_pauses(model, cp_ops, cp, calendar, grid, timing_hint) if wafer_resume else 0
    if cover is not None and cover.get('hasRelaxedCover'):
        joint = (cover['jointRecipeOrder'], cover['jointTypeMasks']) if cover.get('jointStatus') == 'COMPLETE' else None
        type_cover.update(add_monthly_type_profiles(model, cp, cp_ops, ctx['machines'], cover['typeOrder'],
                                                   cover['supportedTypeMasks'], installed=installed,
                                                   introduction_cap=monthly_changeover_cap if installed is not None else None,
                                                   joint=joint, owner_hints=owner_hints,
                                                   separated_owners=cover.get('separatedOwners', ()),
                                                   owner_chains=cover.get('ownerChains', ())))
    add_partition_constraints(model, partition_choices, routes, monthly, cp, grid)
    capacity_cuts = None
    if all_monthly and mode == 'full' and capacity_cut_mode != 'none':
        cutoff = grid.at(ctx['monthEnd'])
        week = grid.duration(7 * DAY)
        windows_for_capacity = tuple(combinations([*range(0, cutoff, week), cutoff], 2))
        maximum_card_setup = max([REFERENCE_MINUTES] + list((data.get('cardSetupMinutes') or {}).values()))
        capacity_cuts = add_cp_capacity_cuts(
            model, cp, cp_ops, ctx['machines'], grid.at, 0, cutoff, processing_ticks=cp_load,
            calendar_intervals=calendar_intervals, hint=hint, group_windows=windows_for_capacity,
            max_setup_ticks=grid.duration((REFERENCE_MINUTES + maximum_card_setup) * MIN),
            charge_setup=capacity_cut_mode == 'setup')
    if group is not None:
        _require_group_moves(model, cp, ctx['machines'], group, group_minimum)
    cp_seconds = monotonic() - started - case_seconds
    bake_stats = None
    if bake_encoding == 'sorted':
        bake = add_sorted_bake_resources(model, bake_ops, ctx['chambers'], grid.at, grid.duration,
                                         horizon, hint=hint, calendar_intervals=bake_intervals)
        bake_stats = dict(poolSizes=bake.pool_sizes, comparators=bake.comparators, pooledOptions=bake.pool_options)
    elif bake_encoding == 'pooled':
        bake = add_pooled_bake_resources(model, bake_ops, ctx['chambers'], grid.at, grid.duration,
                                         horizon, hint=hint, calendar_intervals=bake_intervals)
        bake_stats = dict(poolSizes=bake.pool_sizes, originalOptions=bake.original_options,
                          pooledOptions=bake.pooled_options)
    else:
        bake = add_bake_resources(model, bake_ops, ctx['chambers'], grid.at, grid.duration,
                                  horizon, hint=timing_hint, lock_incumbent_batches=fixed,
                                  lock_incumbent_order=fixed_order,
                                  calendar_intervals=bake_intervals, movable_keys=bake_movable,
                                  wafer_limit=data.get('bakeBatchWaferLimit'))
    bake_seconds = monotonic() - started - case_seconds - cp_seconds
    finish = model.new_int_var(0, horizon, 'last_lot')
    occupied = model.new_int_var(0, horizon, 'occupied_through')
    completed_at = {lot['key']: (routes[lot['key']][-1].end if routes[lot['key']] else grid.at(lot['ready']))
                    for lot in ctx['lots'] if lot['key'] in routes}
    model.add_max_equality(finish, [0, *completed_at.values()])
    bake_end_candidates, bake_end_lag = _undominated_bake_ends(ctx, routes, grid)
    model.add_max_equality(occupied, [finish, *bake_end_candidates])
    if bake_end_lag:
        model.add(occupied <= finish + bake_end_lag)
    wafers = sum(lot['wafer'] * monthly[lot['key']] for lot in ctx['lots'] if lot['key'] in monthly)
    primary_upper = sum(lot['wafer'] for lot in ctx['lots'] if lot['key'] in completed_at
                        and (completed_at[lot['key']] if isinstance(completed_at[lot['key']], int)
                             else completed_at[lot['key']].proto.domain[0]) < grid.at(ctx['monthEnd']))
    objectives = (wafers, cp.monthly_changes, cp.whole_changes, finish, occupied)
    objective_names = OBJECTIVES
    if production:
        add_weekly_reserve(model, ctx, cp, cp_ops, calendar, grid, production)
        transfers, priority_finish = add_production_commitments(model, ctx, cp, cp_ops, monthly, completed_at, grid)
        objective_names = ('monthlyChangeovers', 'lastLot', 'priorityCompletion', 'operationStarts')
        objectives = (cp.monthly_changes, finish, priority_finish,
                      sum(op.block_start for op in (*cp_ops, *bake_ops)))
        if transfers:
            objective_names = ('interruptedTransfers', *objective_names)
            objectives = (sum(transfers), *objectives)
    if strict_month:
        model.add(occupied < grid.at(ctx['monthEnd']))
        objective_names = ('monthlyChangeovers', 'wholeChangeovers', 'lastLot')
        objectives = (cp.monthly_changes, cp.whole_changes, finish)
        if wafer_resume and not isinstance(wafer_pauses, int):
            objective_names = (*objective_names, 'waferPauses')
            objectives = (*objectives, wafer_pauses)
    if monthly_changeover_cap is not None:
        model.add(cp.monthly_changes <= monthly_changeover_cap)
    encoding_seconds = model.hint_seconds
    modeling_seconds = monotonic() - started - encoding_seconds
    assumed_prefix, strict_target, required_wafers = None, None, None
    if timing_hint is not None:
        _hint_timings(model, routes, monthly, grid, ctx['monthEnd'], timing_hint)
        score = overall_objective(timing_hint)
        model.add_hint(finish, grid.at(-score[3]))
        model.add_hint(occupied, grid.at(-score[4]))
        if (not production and not (strict_improve or capped_goal) and resource_order_template is None
                and (mode != 'nominal-calendar' or not any(row.get('grace') for row in hint['borrows']))):
            _incumbent_floor(model, objectives, _rank_targets(score, grid))
    if strict_improve:
        tier = OBJECTIVES.index(strict_improve)
        limits = _rank_targets(challenge_rank, grid)
        assumed_prefix = dict(zip(OBJECTIVES, limits[:tier]))
        for index, value in enumerate(limits[:tier]):
            model.add(objectives[index] == value)
        strict_target = limits[tier] + (1 if tier == 0 else -1)
        model.add(objectives[tier] >= strict_target if tier == 0 else objectives[tier] <= strict_target)
        required_wafers = strict_target if tier == 0 else limits[0]
    cardinality_cuts = add_monthly_cardinality(model, ctx['lots'], monthly, required_wafers, partition_choices)
    if installed is not None:
        from exact_type_flowshop import add_saturated_flowshop_bounds, saturated_flowshop_bounds
        from exact_type_hulls import add_saturated_recipe_hulls

        hull_started, old_hint_seconds = monotonic(), model.hint_seconds
        type_cover['saturatedHulls'] = add_saturated_recipe_hulls(model, cp, cp_ops, ctx['machines'], installed)
        device_types = {machine['id']: machine['type'] for machine in ctx['machines']}
        operation_types = {key: {device_types[device] for device in allowed} for key, allowed in domains.items()}
        type_cover['saturatedFlowshop'] = add_saturated_flowshop_bounds(
            model, routes, saturated_flowshop_bounds(ctx, installed, grid.duration, operation_types=operation_types,
                                                    include_skipped_stages=True))
        modeling_seconds += monotonic() - hull_started - (model.hint_seconds - old_hint_seconds)
    solve_started = monotonic()
    hint_seconds = solve_started - started - modeling_seconds
    hinted = set(model.proto.solution_hint.vars)
    hint_vars = sum(var_index in hinted for var_index, var in enumerate(model.proto.variables)
                    if var.domain[0] != var.domain[-1])
    active_vars = sum(var.domain[0] != var.domain[-1] for var in model.proto.variables)
    borrow_grace = calendar.borrow_grace_state() if calendar is not None else None
    if progress is not None:
        progress(dict(event='model', modelSeconds=modeling_seconds, hintSeconds=hint_seconds,
                      variableCount=len(model.proto.variables),
                      constraintCount=len(model.proto.constraints),
                      activeVariables=active_vars, hintedVariables=hint_vars,
                      modelTimeQuantumUs=grid.quantum, sourceTimeQuantumUs=grid.constant_quantum,
                      timeAnchorQuantumUs=anchor_quantum, borrowGraceModel=borrow_grace,
                      monthlyChangeoverCap=monthly_changeover_cap,
                      monthlyTypeCover=type_cover,
                      bakeOccupiedEndCandidates=len(bake_end_candidates),
                      bakeOccupiedEndMaxLagTicks=bake_end_lag,
                      lotSymmetryGroups=len(lot_classes), lotOrderingRows=symmetry_rows,
                      releaseOrderGroups=len(release_classes), releaseOrderRows=release_order_rows,
                      monthlyWaferCardinalityCuts=cardinality_cuts,
                      capacityCuts=asdict(capacity_cuts) if capacity_cuts is not None else None,
                      monthlyRecipeBoundMachines=lazy_cp.monthly_recipe_rows if lazy_cp is not None else 0,
                      bakePools=bake_stats, cardDominance=card_stats, cpSorting=cp_sorting,
                      cpReorders=cp.reorder_stats if cp_reorder_machines else None))
    scope = {'full': 'all-production-decisions-with-preplaced-cancellation-status',
             'nominal-calendar': 'fixed-production-calendar',
             'fixed-order': 'fixed-assignments-batches-and-orders',
             'fixed-order-calendar': 'fixed-assignments-batches-and-orders-with-movable-appointments',
             'fixed-assignments': 'fixed-assignments-and-batches',
             'neighborhood': ('selected-operations-and-time-windows' if has_neighborhood_windows
                              else 'selected-cp-and-bake-operations')}[mode]
    if required_monthly_lots:
        scope += '-with-required-lots'
    if group is not None:
        scope += '-with-group-chains'
        if group_minimum:
            scope += '-with-required-transfers'
    if neighborhood_flexible_calendar:
        scope += '-with-movable-appointments'
    if selection:
        scope += '-with-explicit-neighborhood-selection'
    if all_monthly:
        scope += '-with-all-lots-in-month'
    if capped_goal:
        scope += '-with-monthly-changeover-cap'
    if cp_order_template:
        scope += '-with-selected-cp-order'
    if cp_reorder_machines:
        scope += '-with-order-free-on-selected-cp-machines'
    if resource_order_template is not None:
        scope += '-with-resource-order-template'
    if retained:
        scope += '-with-fixed-target-prefix-times'
    if cp_sorting is not None:
        scope += '-with-physical-cp-sorting'
    if template_suffix_start_floor is not None:
        scope += '-with-strict-resource-splice-cutoff'
    if partition:
        scope += '-proof-partition'
    if lot_symmetry:
        scope += '-with-interchangeable-lot-order'
    if release_order_symmetry:
        scope += '-with-interchangeable-lot-release-order'
    if grid.quantum > 1:
        scope += '-on-%dus-grid' % grid.quantum
    solver, stages = _solution_stages(model, objectives, deadline, workers,
                                     int(options.get('seed', 0)), progress, scope, primary_upper,
                                     hint is not None and not restricted and (not production or wafer_resume)
                                     and len(cp_ops) >= 256,
                                     strict_improve or capped_goal, all_monthly, record_model_digest, lazy_cp,
                                     save_refinements, solver_presolve,
                                     primary_only or compact_cards or capped_goal is not None or lazy_link_seconds is not None,
                                     lazy_link_seconds, lazy_physical_arcs, deterministic_time, objective_names)
    schedule, rank = None, None
    render_started = monotonic()
    if solver is not None:
        schedule = _render(ctx, routes, cp, bake, solver, grid, stages, monotonic()-started,
                           grace, calendar)
        rank = overall_objective(schedule)
        model_rank = (solver.value(wafers), -solver.value(cp.monthly_changes),
                      -solver.value(cp.whole_changes), -grid.absolute(solver.value(finish)),
                      -grid.absolute(solver.value(occupied)))
        if rank != model_rank:
            raise ValueError('生产评价与求解模型结果不一致：%s vs %s' % (rank, model_rank))
        schedule = make_json_safe(schedule)
    actual_group_moves = None
    if group is not None and schedule is not None:
        actual_group_moves = defaultdict(int)
        for task in schedule['cpTasks']:
            move = group.directions.get((task['lotKey'], task['opIndex']))
            if move is not None and task['type'] == move[1]:
                actual_group_moves[' → '.join(move)] += 1
    return dict(schedule=schedule, stages=stages, rank=rank, mode=mode,
                appointmentIssues=ctx['appointmentIssues'],
                engine='OR-Tools CP-SAT ' + ortools_version, modelTimeQuantumUs=grid.quantum,
                sourceTimeQuantumUs=grid.constant_quantum, timeAnchorQuantumUs=anchor_quantum,
                horizonTicks=horizon, wallBudget=wall_seconds, deterministicBudget=deterministic_time,
                workers=workers, inputSha256=fingerprint,
                borrowGraceModel=borrow_grace,
                variableCount=len(model.proto.variables), constraintCount=len(model.proto.constraints),
                caseSeconds=case_seconds, cpModelSeconds=cp_seconds, bakeModelSeconds=bake_seconds,
                modelSeconds=modeling_seconds, hintSeconds=hint_seconds,
                solveSeconds=render_started-solve_started, activeVariables=active_vars,
                hintedVariables=hint_vars, calendarFreeWaferUpperBound=primary_upper,
                neighborhood=({'size': neighborhood_size, 'offset': neighborhood_offset,
                               'movableCp': len(cp_movable), 'movableBake': len(bake_movable),
                               'windowHours': neighborhood_window_hours,
                               'fillFromOnTimeLots': neighborhood_fill_on_time,
                               'explicitSelection': neighborhood_selection,
                               'groupChain': (dict(group.report, retimingOperations=len(retimable),
                                                   retimingReceivingLots=group_receivers,
                                                   minimumMovesPerHop=group_minimum,
                                                   actualMoves=actual_group_moves)
                                              if group is not None else None)}
                              if mode == 'neighborhood' else None),
                strictImprovement=({'objective': strict_improve, 'assumedPrefix': assumed_prefix,
                                    'target': strict_target,
                                    'status': stages[0]['status'] if stages else 'NOT_RUN'}
                                   if strict_improve else None),
                requiredMonthlyLots=list(required_monthly_lots),
                allMonthly=all_monthly,
                monthlyChangeoverCap=monthly_changeover_cap,
                monthlyTypeCoverRegions=[list(region) for region in monthly_type_regions],
                monthlyTypeCardCapacity=monthly_type_card_capacity,
                monthlyTypePrefixIdle=list(monthly_type_prefix_idle) if monthly_type_prefix_idle is not None else None,
                monthlyTypeGridPrefix=monthly_type_grid_prefix,
                monthlyTypeCalendarPropagation=monthly_type_calendar_propagation,
                monthlyTypeOwnerSeparation=list(monthly_type_owner_separation) if monthly_type_owner_separation else None,
                monthlyTypeOwnerChain=list(monthly_type_owner_chain) if monthly_type_owner_chain else None,
                monthlyTypePropagateOwnerMounts=monthly_type_propagate_owner_mounts,
                profileOwnerHints=profile_owner_hints is not None,
                monthlyTypeCover=type_cover,
                proofPartition=list(partition),
                primaryOnly=primary_only,
                lotSymmetry=lot_symmetry,
                lotSymmetryGroups=len(lot_classes),
                lotOrderingRows=symmetry_rows,
                releaseOrderSymmetry=release_order_symmetry,
                releaseOrderGroups=len(release_classes), releaseOrderRows=release_order_rows,
                cpEncoding=cp_encoding,
                cpSorting=cp_sorting,
                cpReorders=cp.reorder_stats if cp_reorder_machines else None,
                bakeEncoding=bake_encoding,
                bakePools=bake_stats,
                bakeOccupiedEndCandidates=len(bake_end_candidates),
                bakeOccupiedEndMaxLagTicks=bake_end_lag,
                cardDominance=card_stats,
                requestedSolverPresolve=solver_presolve,
                lazyLinkRoundBudget=lazy_link_seconds,
                lazyPhysicalArcs=lazy_physical_arcs,
                routeWindowOperations=len(route_bounds.timing_windows) if route_bounds is not None else 0,
                routeInfeasibleLots=len(route_bounds.infeasible_lots) if route_bounds is not None else 0,
                capacityCuts=asdict(capacity_cuts) if capacity_cuts is not None else None,
                monthlyRecipeBoundMachines=lazy_cp.monthly_recipe_rows if lazy_cp is not None else 0,
                cpOrderTemplateOperations=len(cp_order_template or ()),
                resourceOrderTemplate=resource_order_template is not None,
                fixedTemplateOperations=len(retained),
                templateSuffixStartFloor=template_suffix_start_floor,
                resourceTemplateInputSha256=(resource_order_template.get('changeovers', {}).get('inputSha256')
                                             if resource_order_template is not None else None),
                templateReleaseImpactLots=len(release_impacts),
                renderSeconds=monotonic()-render_started, totalSeconds=monotonic()-started,
                calendarPolicy=('flexible-windows' if calendar is not None else
                                'production-nominal-plus-incumbent-grace' if grace else 'production-nominal'),
                solutionSource=next((row['objective'] for row in reversed(stages)
                                     if row['status'] in ('FEASIBLE', 'OPTIMAL')), None),
                boundScope=scope, objectiveOrder=list(objective_names),
                optimal=sum(row['status'] == 'OPTIMAL' and row['objective'] in objective_names
                                              for row in stages) == len(objective_names))
