"""JSON production rules for commitments, work already started and weekly capacity."""
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path

from input_rules import BAKE_PHYSICAL_CHAMBERS, base_ppn, flow_product, identifier, row_key
from scheduler import DAY, HOUR, cp_occupied_spans, groups, local_day, parse_date

WEEKLY_RESERVE = 5 * HOUR


def validate_production_routes(data):
    path = Path(__file__).resolve().parents[1] / 'config' / 'route_patterns.json'
    allowed = {tuple(row) for row in json.loads(path.read_text(encoding='utf-8'))}
    for product, route in (data.get('flows') or {}).items():
        steps = tuple(operation[0] for operation in route)
        if steps not in allowed:
            raise ValueError(f'产品 {product} 的固定 STEP 不属于七类路线：{" → ".join(steps)}')
    recipe_ids = [row.get('recipe') for row in data.get('recipes') or []]
    if any(not identifier(name) for name in recipe_ids) or len(set(recipe_ids)) != len(recipe_ids):
        raise ValueError('工艺 Recipe 编号不能为空或重复')


def prepare_production(data):
    validate_production_routes(data)
    start = parse_date(data['meta']['start'])
    as_of = parse_date(data.get('asOf'))
    as_of = start if as_of is None else as_of
    end = start + data['meta']['days'] * DAY
    if not start <= as_of < end:
        raise ValueError('asOf 须在本次计划期内')
    emergency = data.get('emergency', False)
    if type(emergency) is not bool:
        raise ValueError('emergency 须为布尔值')
    rows = {row_key(i): row for i, row in enumerate(data.get('lots') or [])}
    keys_by_id = defaultdict(list)
    mes_keys = {}
    equipment = {row['id']: row for row in data.get('eqp', [])}
    progress = {}
    recoveries = {}
    reservations = list(data.get('wip') or [])
    deadlines = {}
    for item in data.get('mps') or []:
        demand = item.get('mps')
        if (not identifier(item.get('ppn')) or type(demand) not in (int, float)
                or not isfinite(demand) or demand < 0 or demand != int(demand)):
            raise ValueError(f"MPS 片数须为非负整数且须提供 PPN：{item.get('ppn', '')}")
    for key, row in rows.items():
        if not isinstance(row, list) or len(row) < 9:
            raise ValueError(f'{key} 须提供至少 9 个 Lot 字段')
        keys_by_id[identifier(row[0])].append(key)
        if len(row) > 10:
            mes_key = identifier(row[10])
            if not mes_key or mes_key in mes_keys:
                raise ValueError(f'Lot 唯一键缺失或重复：{row[10]}')
            mes_keys[mes_key] = key
        quantity = row[3]
        if type(quantity) not in (int, float) or not 1 <= quantity <= 25 or quantity != int(quantity):
            raise ValueError(f'Lot {row[0]}（{key}）的片数须为 1 至 25 的整数：{quantity!r}')
        due = row[9] if len(row) > 9 else row[7]
        instant = parse_date(due)
        if instant is None:
            raise ValueError(f'Lot {row[0]} 须提供整批完工截止时间')
        date_only = ':' not in str(due)
        deadlines[key] = (instant + DAY if date_only else instant, date_only)
        if type(row[8]) is not int:
            raise ValueError(f'Lot {row[0]} 的优先级须为整数')
    snapshots = list(data.get('lotProgress') or [])
    actuals = completion_events(data.get('actuals') or [])

    def reference(record):
        supplied = identifier(record.get('mesLotKey') or record.get('lotKey'))
        lot_id = identifier(record.get('lotId'))
        if supplied:
            return mes_keys.get(supplied, supplied)
        choices = keys_by_id[lot_id]
        if len(choices) > 1:
            raise ValueError(f'重复 LotID {lot_id} 须提供稳定 mesLotKey')
        return choices[0] if choices else ''

    recorded = {reference(record): record for record in snapshots}
    completed_events = {}
    for event in actuals:
        key = reference(event)
        if parse_date(event['completedAt']) > as_of:
            raise ValueError(f"MES 完工事件 {event['eventId']} 晚于快照 {data.get('asOf')}")
        if key not in rows:
            continue
        row = rows[key]
        route = data['flows'].get(flow_product(row[0], row[1], data['flows']), ())
        if not route or base_ppn(event['ppn']) != base_ppn(row[1]) or event['wafers'] != row[3]:
            raise ValueError(f'{key} 的 MES 完工实绩与 PPN、片数或工艺路线不一致')
        if key in completed_events:
            raise ValueError(f'{key} 存在多个不同的完工事件')
        completed_events[key] = event['eventId']
        if key in recorded:
            other = recorded[key]
            if (other['completedOperations'] != len(route) or other.get('active')
                    or parse_date(other.get('readyAt')) != parse_date(event['completedAt'])):
                raise ValueError(f'{key} 的完工事件与 Lot 进度不一致')
            continue
        snapshot = dict(lotId=row[0], lotKey=row[10] if len(row) > 10 else key,
                        completedOperations=len(route), readyAt=event['completedAt'])
        snapshots.append(snapshot)
        recorded[key] = snapshot

    for record in snapshots:
        key = reference(record)
        lot_id = identifier(record.get('lotId'))
        if key not in rows or key in progress:
            raise ValueError(f'lotProgress 的 Lot Key 无效或重复：{key}')
        row = rows[key]
        if lot_id and lot_id != identifier(row[0]):
            raise ValueError(f'{key} 的 Lot ID 与输入批清单不一致')
        if any((identifier(item.get('lotKey')) == key if item.get('lotKey') else
                identifier(item.get('lotId')) == identifier(row[0])) for item in data.get('wip') or []):
            raise ValueError(f'{key} 已在 lotProgress 登记，请移除重复的 wip 占用')
        route = data['flows'].get(flow_product(row[0], row[1], data['flows']), [])
        done = record['completedOperations']
        if type(done) is not int or not 0 <= done <= len(route) or not route:
            raise ValueError(f'{key} 的 completedOperations 超出工艺路线')
        release = parse_date(row[4])
        ready = parse_date(record['readyAt']) if done else release
        if ready is None or ready < release or (done and ready > as_of):
            raise ValueError(f'{key} 的已完工工序时间无效')
        state = dict(offset=done, ready=ready, actual=dict(record, lotKey=key))
        active = record.get('active')
        if active:
            if done == len(route):
                raise ValueError(f'{key} 已全部完工，不能同时有开工工序')
            step, recipe, _ = route[done]
            status = active['status']
            begin = parse_date(active['start'])
            if not ready <= begin <= as_of:
                raise ValueError(f'{key} 的开工时间无效')
            if status == 'INTERRUPTED' and step.startswith('CP'):
                eqp = identifier(active['eqp'])
                machine = equipment.get(eqp)
                count = active['completedWafers']
                if (machine is None or machine['status'] == 'RUN' or 'OVEN' in machine['type']
                        or machine['type'] not in groups(row[2])
                        or type(count) is not int or not 0 <= count < row[3]):
                    raise ValueError(f'{key} 的故障机台或已加工片数无效')
                recover = parse_date(active.get('recoverAt'))
                if recover is not None and recover <= as_of:
                    raise ValueError(f'{key} 的预计恢复时间须晚于 asOf')
                if recover is not None:
                    recoveries[eqp] = max(recoveries.get(eqp, recover), recover)
                state.update(remaining=row[3] - count, resumeMachine=eqp, recoverAt=recover)
            elif status == 'RUNNING':
                finish = parse_date(active['end'])
                if finish <= as_of:
                    raise ValueError(f'{key} 的预计工序结束时间须晚于 asOf')
                reserve = dict(lotId=row[0], lotKey=key, step=step, start=active['start'], end=active['end'])
                if step.startswith('CP'):
                    eqp = identifier(active['eqp'])
                    machine = equipment.get(eqp)
                    if (machine is None or machine['status'] != 'RUN' or 'OVEN' in machine['type']
                            or machine['type'] not in groups(row[2])):
                        raise ValueError(f'{key} 的加工中机台无效，宕机请登记 INTERRUPTED')
                    reserve.update(eqp=eqp, recipe=recipe, card=identifier(active['card']))
                    if not reserve['card']:
                        raise ValueError(f'{key} 的在制 CP 必须提供当前针卡')
                    reservations.append(reserve)
                elif step == 'BAKE':
                    chamber = identifier(active['chamber'])
                    ovens = [m['id'] for m in equipment.values() if 'OVEN' in m['type']]
                    bake = data.get('bakeResources') or {}
                    oven_ids = ovens or bake.get('ids') or [f'BAKE-{i:02d}' for i in range(1, int(bake.get('machines') or 7)+1)]
                    count = bake.get('chambers', BAKE_PHYSICAL_CHAMBERS)
                    if chamber not in {f'{oven}-C{i}' for oven in oven_ids for i in range(1, count+1)}:
                        raise ValueError(f'{key} 的在制 BAKE 炉腔不存在：{chamber}')
                    cooling_end = parse_date(active['resourceEnd'])
                    if cooling_end != finish + 2 * HOUR:
                        raise ValueError(f'{key} 的炉腔释放须为加工结束后两小时')
                    if finish != begin + 26 * HOUR:
                        raise ValueError(f'{key} 的开工 BAKE 需要 2 小时升温和 24 小时加工')
                    reserve.update(chamber=chamber, recipe=recipe, end=active['resourceEnd'])
                    reservations.append(reserve)
                elif step == 'QTIME1':
                    if begin != ready or finish != begin + int(recipe) * 60_000:
                        raise ValueError(f'{key} 的在制 QTIME1 时间与工艺不符')
                state.update(offset=done+1, ready=finish)
            else:
                raise ValueError(f'{key} 的开工状态与工序不匹配：{status}')
        progress[key] = state
    bake_loads = defaultdict(list)
    for item in reservations:
        if item.get('chamber'):
            bake_loads[item['chamber'], parse_date(item['start']), parse_date(item['end'])].append(item)
    for (chamber, _, _), members in bake_loads.items():
        if len(members) > 4 or (len(members) > 1 and
                (not all(item.get('recipe') for item in members) or len({item['recipe'] for item in members}) != 1)):
            raise ValueError(f'{chamber} 的在制炉批必须同 Recipe 且最多 4 Lot')
    prepared = dict(data, wip=reservations, lotProgress=[state['actual'] for state in progress.values()],
                    _uniformChangeover=True)
    if 'actuals' in data:
        prepared['actuals'] = actuals
    return prepared, dict(asOf=as_of, emergency=emergency, progress=progress, deadlines=deadlines,
                          recoveries=recoveries)


def completion_events(events):
    unique = {}
    for row in events:
        event_id = identifier(row.get('eventId') or row.get('id'))
        completed = parse_date(row.get('completedAt'))
        value = row.get('wafers')
        if (not event_id or completed is None or not identifier(row.get('ppn'))
                or type(value) not in (int, float) or not isfinite(value) or value < 0 or value != int(value)):
            raise ValueError('MES 完工事件须提供 eventId、ppn、completedAt 和非负整数 wafers')
        signature = (identifier(row['ppn']), completed, int(value), identifier(row.get('lotId')),
                     identifier(row.get('mesLotKey') or row.get('lotKey')))
        if event_id in unique:
            if unique[event_id][0] != signature:
                raise ValueError(f'MES 完工事件 {event_id} 的重复记录内容不一致')
        else:
            unique[event_id] = (signature, dict(row, id=event_id, eventId=event_id))
    return [row for _, row in unique.values()]


def historical_wafers(data, start, end):
    # Tracked Lots are counted once, using their actual final operation timestamp.
    tracked = {identifier(row[0]) for row in data.get('lots') or []}
    mes_keys = {identifier(row[10]) for row in data.get('lots') or [] if len(row) > 10}
    totals = defaultdict(int)
    for row in completion_events(data.get('actuals') or []):
        mes_key = identifier(row.get('mesLotKey') or row.get('lotKey'))
        if (not start <= parse_date(row['completedAt']) <= end
                or (mes_key in mes_keys if mes_key else identifier(row.get('lotId')) in tracked)):
            continue
        value = row['wafers']
        if type(value) not in (int, float) or not isfinite(value) or value < 0 or value != int(value):
            raise ValueError(f"实绩片数须为非负整数：{row.get('id', '')}")
        totals[base_ppn(row['ppn'])] += int(value)
    return dict(totals)


def add_production_commitments(model, ctx, cp, operations, monthly, completed_at, grid):
    production = ctx['production']
    actual = historical_wafers(ctx['data'], ctx['start'], production['asOf'])
    by_product = defaultdict(list)
    eligible = [lot for lot in ctx['lots'] if lot['key'] in monthly]
    for lot in eligible:
        by_product[base_ppn(lot['prod'])].append(lot['wafer'] * monthly[lot['key']])
    for product, demand in ctx['prodMps'].items():
        if type(demand) not in (int, float) or not isfinite(demand) or demand < 0 or demand != int(demand):
            raise ValueError(f'MPS 片数须为非负整数：{product}')
        model.add(sum(by_product[product]) + int(actual.get(product, 0)) >= int(demand))

    transfers = []
    for op in operations:
        if op.recovery_machine is None:
            continue
        choice = cp.machine_assignment(op.lot_key, op.op_index)
        original = cp.machine_indices[op.recovery_machine]
        recover = production['recoveries'][op.recovery_machine]
        if isinstance(choice, int):
            if choice == original:
                model.add(op.block_start >= grid.at(recover))
            continue
        stayed = model.new_bool_var('resume_after_recovery')
        model.add(choice == original).only_enforce_if(stayed)
        model.add(choice != original).only_enforce_if(~stayed)
        model.add(op.block_start >= grid.at(recover)).only_enforce_if(stayed)
        transfers.append(~stayed)
    levels = {value: i+1 for i, value in enumerate(sorted({lot['priority'] for lot in eligible}))}
    priority_finish = sum(levels[lot['priority']] * completed_at[lot['key']] for lot in eligible)
    return transfers, priority_finish


def reserve_windows(as_of, end):
    """Calendar weeks in site time, clipped to the remaining plan period."""
    day = local_day(as_of)
    monday = day - ((int((day + 8 * HOUR) // DAY) + 3) % 7) * DAY
    while monday < end:
        next_week = monday + 7 * DAY
        yield max(as_of, monday), min(end, next_week)
        monday = next_week


def _overlap(model, start, end, first, last):
    if isinstance(start, int) and isinstance(end, int):
        return max(0, min(last, end) - max(first, start))
    left = model.new_int_var(first, max(first, start.proto.domain[-1]) if hasattr(start, 'proto') else max(first, start), '')
    right = model.new_int_var(min(last, end.proto.domain[0]) if hasattr(end, 'proto') else min(last, end), last, '')
    model.add_max_equality(left, [first, start])
    model.add_min_equality(right, [last, end])
    used = model.new_int_var(0, last-first, '')
    model.add_max_equality(used, [0, right-left])
    return used


def _union(blocks):
    merged = []
    for start, end in sorted(blocks):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return merged


def _capacity_groups(machines, recoveries):
    types = defaultdict(list)
    for machine in machines:
        if machine['available'] or machine['id'] in recoveries:
            types[machine['type']].append(machine)
    return types


def add_weekly_reserve(model, ctx, cp, operations, calendar, grid, production):
    if production['emergency']:
        return
    recoveries = {key: grid.at(value) for key, value in production['recoveries'].items()}
    indices = cp.machine_indices
    windows = [(grid.at(a), grid.at(b)) for a, b in reserve_windows(production['asOf'], ctx['monthEnd'])]
    for group, machines in _capacity_groups(ctx['machines'], recoveries).items():
        members = {indices[machine['id']] for machine in machines}
        machine_ids = {machine['id'] for machine in machines}
        fixed = [(machine['id'], grid.at(begin), grid.at(end)) for machine in machines
                 for begin, end in _union(machine['_blocks'])]
        appointments = [(entry.start, grid.duration(entry.record['hours'] * HOUR),
                         key, None) for entry in calendar.maintenance
                        for key in entry.record['resources'] if key in machine_ids]
        appointments.extend((entry.start, grid.duration(entry.record['duration']), entry.record['eqp'], entry.restore)
                            for entry in calendar.borrows if entry.record['eqp'] in machine_ids)
        assigned = []
        for op in operations:
            if group not in op.allowed_types:
                continue
            choice = cp.machine_assignment(op.lot_key, op.op_index)
            if isinstance(choice, int):
                if choice in members:
                    assigned.append((op, None))
                continue
            belongs = model.new_bool_var('')
            domain = [(i,) for i in sorted(members)]
            model.add_allowed_assignments([choice], domain).only_enforce_if(belongs)
            model.add_forbidden_assignments([choice], domain).only_enforce_if(~belongs)
            assigned.append((op, belongs))
        for first, last in windows:
            available_from = {key: min(last, max(first, recoveries.get(key, first))) for key in machine_ids}
            fixed_used = sum(_overlap(model, begin, end, available_from[key], last)
                             for key, begin, end in fixed)
            movable_occupancy = []
            for start, duration, key, present in appointments:
                usable_from = available_from[key]
                if usable_from == last:
                    continue
                if isinstance(start, int):
                    clipped = _overlap(model, start, start + duration, usable_from, last)
                else:
                    end = model.new_int_var(start.proto.domain[0] + duration, start.proto.domain[-1] + duration, '')
                    model.add(end == start + duration)
                    clipped = _overlap(model, start, end, usable_from, last)
                movable_occupancy.append(_when_present(model, clipped, present, last-usable_from))
            capacity = sum(last - begin for begin in available_from.values()) - fixed_used
            regular_limit = model.new_int_var(0, capacity, '')
            model.add_max_equality(regular_limit,
                                   [0, capacity - sum(movable_occupancy) - grid.duration(WEEKLY_RESERVE)])
            terms = []
            for op, present in assigned:
                if op.end.proto.domain[-1] <= first or op.block_start.proto.domain[0] >= last:
                    continue
                clipped = _overlap(model, op.block_start, op.end, first, last)
                occupied = _when_present(model, clipped, present, last-first)
                for pause in op.pauses:
                    clipped_pause = _overlap(model, pause.start, pause.end, first, last)
                    occupied -= _when_present(model, clipped_pause, pause.active, last-first)
                terms.append(occupied)
            model.add(sum(terms) <= regular_limit)


def _when_present(model, value, present, limit):
    if present is None:
        return value
    if isinstance(value, int):
        return value * present
    used = model.new_int_var(0, limit, '')
    model.add(used == value).only_enforce_if(present)
    model.add(used == 0).only_enforce_if(~present)
    return used


def weekly_capacity(schedule, as_of, recoveries):
    report = []
    groups = _capacity_groups(schedule['machines'], recoveries)
    for first, last in reserve_windows(as_of, schedule['monthEnd']):
        for group, machines in groups.items():
            available = used = 0
            for machine in machines:
                usable_from = min(last, max(first, recoveries.get(machine['id'], first)))
                fixed = sum(max(0, min(end, last) - max(begin, usable_from))
                            for begin, end in _union(machine['pm'] + machine['reserved']))
                available += last - usable_from - fixed
                used += sum(max(0, min(finish, last) - max(begin, first))
                            for task in machine['tasks'] for begin, finish in cp_occupied_spans(task))
            report.append(dict(type=group, start=first, end=last, availableHours=available/HOUR,
                               scheduledHours=used/HOUR, remainingHours=(available-used)/HOUR))
    return report
