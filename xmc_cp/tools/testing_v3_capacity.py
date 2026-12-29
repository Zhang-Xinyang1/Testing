"""Necessary capacity check for Excel cold-start monthly production planning."""
from collections import Counter, defaultdict

from exact_calendar import production_appointment_windows
from platforms import card_type_allows, dedicated_card_types, split_platforms
from production_rules import WEEKLY_RESERVE, reserve_windows
from scheduler import DAY, HOUR, MIN, parse_date


def _overlap(start, duration, first, last):
    return max(0, min(last, start + duration) - max(first, start))


def check_capacity(data):
    """Compare mandatory pure processing to a generous machine-group capacity bound."""
    if data.get('wip') or data.get('lotProgress') or data.get('actuals') or data.get('asOf'):
        return []
    start = parse_date(data['meta']['start'])
    end = start + data['meta']['days'] * DAY
    equipment = {row['id']: row['type'] for row in data['eqp']
                 if row.get('status') == 'RUN' and 'OVEN' not in row['type']}
    machine_counts = Counter(equipment.values())
    recipe_cards = {row['recipe']: row['cards'] for row in data['recipes']}
    restrictions = dedicated_card_types(data)
    forbidden = {(row['eqp'], row['recipe']) for row in data['constraints']}
    demand = Counter()
    products = defaultdict(Counter)
    for lot in data['lots']:
        product, groups, quantity = lot[1], split_platforms(lot[2]), lot[3]
        for step, recipe, time in data['flows'][product]:
            if not step.startswith('CP'):
                continue
            eligible = {
                group for machine, group in equipment.items()
                if group in groups and (machine, recipe) not in forbidden
                and any(card_type_allows(restrictions, card, group) for card in recipe_cards[recipe])
            }
            if len(eligible) == 1:
                group = next(iter(eligible))
                processing = time * quantity * MIN
                demand[group] += processing
                products[group][product] += processing

    windows_by_group = defaultdict(list)
    for kind, records in (('borrow', data['borrow']), ('pm', data['pm'])):
        for row in records:
            group = equipment.get(row['eqp'])
            if group is None or row.get('cancelled'):
                continue
            if row.get('executed'):
                fixed = parse_date(row.get('actualStart') or row.get('start'))
                windows = [(fixed, fixed)] if fixed is not None else []
            else:
                windows = production_appointment_windows(kind, row, start)
            # Empty appointment windows are checked by the full calendar model.
            if windows:
                windows_by_group[group].append((windows, row['hours'] * HOUR))

    results = []
    for group, count in sorted(machine_counts.items()):
        appointments = windows_by_group[group]
        gross = count * (end - start)
        occupied = sum(min(_overlap(at, length, start, end)
                           for window in windows for at in window)
                       for windows, length in appointments)
        guaranteed_reserve = 0
        for first, last in reserve_windows(start, end):
            most_occupied = sum(max(_overlap(at, length, first, last)
                                    for low, high in windows
                                    for at in (low, high, min(high, max(low, first))))
                                for windows, length in appointments)
            available_at_least = max(0, count * (last - first) - most_occupied)
            guaranteed_reserve += min(WEEKLY_RESERVE, available_at_least)
        capacity = max(0, gross - occupied - guaranteed_reserve)
        results.append(dict(
            type=group, machineCount=count, grossHours=gross / HOUR,
            minimumAppointmentHours=occupied / HOUR, minimumReserveHours=guaranteed_reserve / HOUR,
            availableUpperHours=capacity / HOUR, requiredPureHours=demand[group] / HOUR,
            overloadHours=max(0, demand[group] - capacity) / HOUR,
            productPureHours={product: hours / HOUR for product, hours in products[group].most_common()},
        ))
    return results


def format_infeasibility(workbook, month, lot_count, wafer_count, rows, *, actual_lots=False):
    lot_basis = '从 Lot 明细读取' if actual_lots else '按 MPS 拆分生成'
    lines = [
        '# 计划月产能核对',
        '',
        f'输入为 {workbook.name}，计划月份 {month}。需求为 {wafer_count:g} 片，{lot_basis} {lot_count} 个 Lot。',
        '',
        '**当前输入的工时和设备约束下，计划月全量 MPS 不可行。**',
        '',
        'CP 纯加工按工艺 TIME（分钟/片）乘 Lot 片数。可用机时上界扣除必占的借机、PM 和周预留，尚未计换线及工序等待。',
        '',
        '| CP 机台组 | 台数 | 总机时 | 至少占用的借机与 PM | 周预留 | 可用机时上界 | 纯加工需求 | 超载机时 |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for row in rows:
        values = [row[key] for key in ('grossHours', 'minimumAppointmentHours', 'minimumReserveHours',
                                      'availableUpperHours', 'requiredPureHours', 'overloadHours')]
        lines.append(f"| {row['type']} | {row['machineCount']} | " + ' | '.join(f'{v:,.1f}' for v in values) + ' |')
    lines += ['', '## 超载组的主要产品', '']
    for row in rows:
        if row['overloadHours'] > 0:
            details = '、'.join(f'{p} {v:,.1f} 小时' for p, v in list(row['productPureHours'].items())[:4])
            lines.append(f"- {row['type']} 纯加工已超出可用上界 {row['overloadHours']:,.1f} 小时。主要产品为 {details}。")
    lines += [
        '',
        '请按产品核对工时表数值与实际生产记录的计量单位、加工时长和设备资格。',
        '',
        '产能核对已证明当前输入无解。数据可行时，完整 CP-SAT 按计划月换线、全程换线、末批完工时间的顺序优化。',
    ]
    return '\n'.join(lines) + '\n'
