"""Select complete-schedule neighborhoods around critical late routes."""

from collections import defaultdict
from bisect import bisect_left

from scheduler import HOUR


def parse_neighborhood_selection(payload):
    """Read explicit JSON operation and appointment selections for restricted search."""
    allowed = {'cp', 'bake', 'cpMachines', 'pmIds', 'borrowIds', 'allowBorrowGrace'}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise ValueError('无效的显式邻域选项')
    selection = {}
    for field in ('cp', 'bake'):
        if field not in payload:
            continue
        rows = payload[field]
        if not isinstance(rows, list) or any(not isinstance(row, dict) or set(row) != {'lotKey', 'opIndex'}
                or not isinstance(row['lotKey'], str) or not row['lotKey']
                or type(row['opIndex']) is not int or row['opIndex'] < 0 for row in rows):
            raise ValueError('显式工序需提供 Lot 行键和非负工序索引')
        selection[field] = {(row['lotKey'], row['opIndex']) for row in rows}
    for field in ('pmIds', 'borrowIds'):
        if field not in payload:
            continue
        if not isinstance(payload[field], list) or any(not isinstance(key, str) or not key for key in payload[field]):
            raise ValueError('预约选择需提供预约 ID 数组')
        selection[field] = frozenset(payload[field])
    if 'cpMachines' in payload:
        machines = payload['cpMachines']
        if not isinstance(machines, list) or not machines or any(not isinstance(name, str) or not name for name in machines):
            raise ValueError('CP 调整范围须列出至少一台设备')
        selection['cpMachines'] = frozenset(machines)
    if 'allowBorrowGrace' in payload:
        if type(payload['allowBorrowGrace']) is not bool:
            raise ValueError('借机顺延选项须为布尔值')
        selection['allowBorrowGrace'] = payload['allowBorrowGrace']
    return selection


def neighborhood_operations(schedule, size, offset=0, required_lots=(), fill_on_time=False):
    """Return unlocked CP operations and whole BAKE batches near late Lots."""
    if size < 1 or offset < 0:
        raise ValueError('邻域大小须为正，偏移量须非负')
    end = schedule['monthEnd']
    lots = {lot['key']: lot for lot in schedule['lots'] if lot.get('complete') is not None}
    late = sorted((lot for lot in lots.values() if lot['complete'] >= end),
                  key=lambda lot: (lot['complete'] - end + 1) / lot['wafer'])
    pool = late or sorted(lots.values(), key=lambda lot: -lot['complete'])
    selected = pool[offset % len(pool):] + pool[:offset % len(pool)] if pool else []
    required = set(required_lots)
    if required - lots.keys():
        raise ValueError('所指定 Lot 在提示排程中缺少完整路线')
    ordinary = [lot['key'] for lot in selected if lot['key'] not in required]
    if fill_on_time and late and len(ordinary) + len(required) < size:
        on_time = sorted((lot for lot in lots.values() if lot['complete'] < end),
                         key=lambda lot: (-lot['complete'], lot['key']))
        ordinary.extend(lot['key'] for lot in on_time if lot['key'] not in required)
    focal = required | set(ordinary[:max(0, size - len(required))])

    cp_keys = {(task['lotKey'], task['opIndex'])
               for task in schedule['cpTasks'] if task['lotKey'] in focal}
    neighbors = set()
    for machine in schedule['machines']:
        tasks = sorted(machine['tasks'], key=lambda task: task['blockStart'])
        for index, task in enumerate(tasks):
            if task['lotKey'] not in focal:
                continue
            for peer in tasks[max(0, index-1):index+2]:
                key = peer['lotKey'], peer['opIndex']
                cp_keys.add(key)
                if peer['lotKey'] in lots and abs(peer['start'] - task['start']) <= 12 * HOUR:
                    neighbors.add(peer['lotKey'])

    member_keys = defaultdict(set)
    unlocked_batches = set()
    recipes = defaultdict(list)
    for key, lot in lots.items():
        for task in lot['routeTasks']:
            if task['step'] != 'BAKE':
                continue
            batch = task['batchId']
            member_keys[batch].add((key, task['opIndex']))
            if key in focal or (key in neighbors and abs(task['end'] - end) <= 4 * HOUR):
                unlocked_batches.add(batch)
    for batch in schedule['batches']:
        recipes[batch['recipe']].append(batch)
    focal_batches = set(unlocked_batches)
    for batches in recipes.values():
        ordered = sorted(batches, key=lambda batch: (batch['start'], batch['id']))
        for index, batch in enumerate(ordered):
            if batch['id'] not in focal_batches:
                continue
            for peer in ordered[max(0, index-1):index+2]:
                if abs(peer['start'] - batch['start']) <= 6 * HOUR:
                    unlocked_batches.add(peer['id'])
    protected = {(record['grace']['lotKey'], record['grace']['opIndex'])
                 for record in schedule['borrows'] if record.get('grace')}
    bake_keys = set().union(*(member_keys[batch] for batch in unlocked_batches))
    return cp_keys - protected, bake_keys


def group_retiming_operations(schedule, group, movable_cp, include_receivers=False):
    """Allow times of related retained operations to move without reassigning them."""
    routes = {lot['key']: lot['routeTasks'] for lot in schedule['lots']}
    affected = set(group.affected_lots) | set(group.target_lots)
    by_machine_type, movable_tasks = defaultdict(list), {}
    for machine in schedule['machines']:
        tasks = sorted(machine['tasks'], key=lambda task: task['blockStart'])
        if include_receivers and tasks:
            by_machine_type[machine['type']].append(([task['blockStart'] for task in tasks], tasks))
        for index, task in enumerate(tasks):
            key = task['lotKey'], task['opIndex']
            if key not in movable_cp:
                continue
            movable_tasks[key] = task
            affected.update(peer['lotKey'] for peer in tasks[max(0, index-1):index+2])
    if include_receivers:
        for key, (_, destination) in group.directions.items():
            task = movable_tasks.get(key)
            if task is None:
                continue
            options = []
            for clocks, tasks in by_machine_type[destination]:
                insertion = bisect_left(clocks, task['blockStart'])
                neighbors = tasks[max(0, insertion-1):insertion+1]
                idle = (max(0, neighbors[1]['blockStart'] - neighbors[0]['end'])
                        if len(neighbors) == 2 else 0)
                distance = min(abs(peer['blockStart'] - task['blockStart']) for peer in neighbors)
                options.append((idle-distance, neighbors))
            if options:
                affected.update(peer['lotKey'] for peer in max(options, key=lambda item: item[0])[1])
    batches = {task['batchId'] for key in affected for task in routes[key]
               if task['step'] == 'BAKE'}
    return {(key, task['opIndex']) for key, route in routes.items() for task in route
            if key in affected or task.get('batchId') in batches}
