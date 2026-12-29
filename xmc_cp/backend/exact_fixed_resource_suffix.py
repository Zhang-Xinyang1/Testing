"""Select and verify the immutable resources of a cross-scenario prefix repair."""

from collections import Counter
from dataclasses import dataclass
from math import isfinite

from exact_prefix_splice import _index, _is_cp, _members, _operations, _resource, _resource_start


@dataclass(frozen=True)
class FixedResourceSuffix:
    fixed_operations: tuple
    movable_cp: tuple
    movable_bake: tuple
    first_fixed_preparation: tuple
    counts: dict


def _task_index(schedule):
    return _operations(_index(schedule['lots'], lambda row: row['key']))


def select_fixed_resource_suffix(schedule, cutoff, *, unlock_bakes=()):
    """Hold entire crossing operations, the suffix and borrowing CP witnesses."""
    if type(cutoff) not in (int, float) or not isfinite(cutoff):
        raise ValueError('The suffix cutoff must be a finite clock')
    operations = _task_index(schedule)
    members = _members(operations)
    unlocked = set(unlock_bakes)
    if unlocked - members.keys():
        raise ValueError('An unlocked furnace batch must exist in the source schedule')
    borrowed_cp = {(grace['lotKey'], grace['opIndex'])
                   for row in schedule.get('borrows', ()) if (grace := row.get('grace'))
                   and grace['evidenceSource'] == 'scheduled-cp'}
    if any(key not in operations or not _is_cp(operations[key]) for key in borrowed_cp):
        raise ValueError('A borrowing witness must reference a source CP operation')
    counts = Counter()
    fixed, cp, bake = [], [], []
    for key, task in sorted(operations.items()):
        if not _resource(task):
            continue
        is_cp = _is_cp(task)
        begin = _resource_start(task)
        end = task['end'] if is_cp else task['resourceEnd']
        phase = 'cp' if is_cp else 'bake'
        before = begin < cutoff
        crosses = before and end > cutoff
        counts['prefix_' + phase] += before
        counts['crossing_' + phase] += crosses
        release = not is_cp and task['batchId'] in unlocked
        if (not before or crosses or key in borrowed_cp) and not release:
            fixed.append(key)
        else:
            (cp if is_cp else bake).append(key)
    fixed_set = set(fixed)
    if any(any(key in fixed_set for key in rows) and not all(key in fixed_set for key in rows)
           for rows in members.values()):
        raise ValueError('Fixed resources must preserve a complete BAKE batch')
    first = {}
    for key, task in sorted(((key, operations[key]) for key in fixed if _is_cp(operations[key])),
                            key=lambda item: (item[1]['blockStart'], item[0])):
        first.setdefault(task['machine'], (key, task.get('fromRecipe'), task.get('fromCard')))
    return FixedResourceSuffix(tuple(fixed), tuple(cp), tuple(bake), tuple(first.values()), dict(counts))


def check_fixed_resource_suffix(source, candidate, scope):
    """Check real fixed operation, preparation, chamber and appointment evidence."""
    old, new = _task_index(source), _task_index(candidate)
    old_members, new_members = _members(old), _members(new)
    errors = []
    for key in scope.fixed_operations:
        before = old[key]
        after = new.get(key)
        if after is None or after['step'] != before['step']:
            errors.append(dict(operation=key, field='route'))
            continue
        if _is_cp(before):
            fields = ('recipe', 'machine', 'card', 'blockStart', 'start', 'end',
                      'recipePrepMs', 'cardPrepMs', 'setupCategory')
        else:
            fields = ('recipe', 'chamber', 'start', 'processStart', 'end', 'resourceEnd')
            if set(old_members[before['batchId']]) != set(new_members[after['batchId']]):
                errors.append(dict(operation=key, field='batch-membership'))
        errors.extend(dict(operation=key, field=field) for field in fields if before[field] != after[field])
    for key, recipe, card in scope.first_fixed_preparation:
        after = new.get(key, {})
        if (after.get('fromRecipe'), after.get('fromCard')) != (recipe, card):
            errors.append(dict(operation=key, field='first-fixed-preparation'))
    for name, fields in (('pmRecords', ('eqp', 'start', 'end', 'resources', 'status')),
                         ('borrows', ('eqp', 'start', 'end', 'status', 'grace'))):
        old_records = {row['id']: [row.get(field) for field in fields] for row in source[name]}
        new_records = {row['id']: [row.get(field) for field in fields] for row in candidate[name]}
        errors.extend(dict(appointment=key, field=name) for key in sorted(old_records.keys() | new_records.keys())
                      if old_records.get(key) != new_records.get(key))
    return errors
