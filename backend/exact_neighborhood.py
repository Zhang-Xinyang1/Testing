"""Select complete-schedule neighborhoods around critical late routes."""

from collections import defaultdict

from scheduler import HOUR


def neighborhood_operations(schedule, size, offset=0, required_lots=()):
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
