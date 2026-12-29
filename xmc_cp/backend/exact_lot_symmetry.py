"""Break interchangeable row identities in a full production search."""

from collections import defaultdict
from itertools import groupby, pairwise
import json
from math import isfinite

from input_rules import parse_datetime, row_key


def _identity_references(value, bound_keys, bound_ids):
    if isinstance(value, dict):
        for field, child in value.items():
            if isinstance(field, str) and field.startswith('LOT-'):
                bound_keys.add(field)
            if field in ('lotKey', 'lotKeys', 'lotId', 'lotIds'):
                found = bound_keys if field.startswith('lotKey') else bound_ids
                if isinstance(child, str):
                    found.add(child)
                elif isinstance(child, (list, tuple)):
                    found.update(item for item in child if isinstance(item, str))
            _identity_references(child, bound_keys, bound_ids)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _identity_references(child, bound_keys, bound_ids)


def _is_resource(step):
    return step.startswith('CP') or step == 'BAKE'


def equivalent_lot_classes(ctx):
    """Group unbound, routable lots with identical production requirements.

    A permutation moves the entire route, resource assignments, batch memberships
    and any movable borrow witness together. Rerendering attaches the destination
    row's original identity. The caller must exclude identity-dependent subproblems.
    """
    return _classes(ctx, same_release=True)


def template_release_classes(ctx):
    """Return target labels in earliest-release order for a candidate replay.

    Routes with different release times may share a group here. This grouping
    is only a template heuristic and is not a valid symmetry restriction.
    """
    return _classes(ctx, same_release=False)


def release_order_classes(ctx):
    """Group CP-first interchangeable Lots into buckets with equal releases.

    Earlier labels can take earlier complete physical trajectories because
    their only differing lower bound is the Lot release at the first CP.
    The caller must use a domain without constraints on specific Lot keys.
    """
    lots = {lot['key']: lot for lot in ctx['lots']}
    result = []
    for candidates in template_release_classes(ctx):
        if not lots[candidates[0]]['ops'][0][0].startswith('CP'):
            continue
        releases = sorted((parse_datetime(lots[key]['release']), key) for key in candidates)
        buckets = tuple(tuple(key for _, key in group)
                        for _, group in groupby(releases, key=lambda item: item[0]))
        if len(buckets) < 2:
            continue
        ready = [{lots[key]['ready'] for key in keys} for keys in buckets]
        if any(len(clocks) != 1 for clocks in ready) or any(max(left) > min(right) for left, right in pairwise(ready)):
            continue
        result.append(buckets)
    return tuple(sorted(result))


def _classes(ctx, *, same_release):
    data = ctx['data']
    bound_keys, bound_ids = set(), set()
    # Fixed WIP, excluded import rows and any other explicit references in the
    # raw business inputs or options cannot take part in a permutation.
    _identity_references({key: value for key, value in data.items() if key != 'lots'}, bound_keys, bound_ids)
    _identity_references(ctx.get('wip', ()), bound_keys, bound_ids)
    _identity_references(ctx.get('options', {}), bound_keys, bound_ids)
    extensions = {row_key(index): json.dumps(row[9:], sort_keys=True, ensure_ascii=False, allow_nan=False)
                  for index, row in enumerate(data.get('lots', ())) if len(row) > 9}
    classes = defaultdict(list)
    for lot in ctx['lots']:
        key = lot['key']
        if key in bound_keys or lot['id'] in bound_ids or lot.get('unscheduledReason'):
            continue
        route = tuple(tuple(operation) for operation in lot['ops'])
        if not any(_is_resource(step) for step, _, _ in route):
            continue
        release = parse_datetime(lot['release'])
        signature = (lot['prod'], route, tuple(lot['allowedTypes']), lot['platform'], lot['wafer'],
                     lot['week'], lot['weeklyDue'], lot['monthlyDue'], type(lot['priority']),
                     lot['priority'], extensions.get(key))
        if same_release:
            signature += (release, lot['ready'])
        classes[signature].append((lot['ready'], key))
    return tuple(sorted(tuple(key for _, key in sorted(labels)) for labels in classes.values() if len(labels) > 1))


def add_lot_ordering(model, routes, classes):
    """Only order the first CP preparation or BAKE start within each class."""
    count = 0
    for keys in classes:
        starts = [next(operation.block_start for operation in routes[key] if _is_resource(operation.step))
                  for key in sorted(keys)]
        for earlier, later in pairwise(starts):
            model.add(earlier <= later)
            count += 1
    return count


def add_release_ordering(model, routes, classes, *, absent_at=None):
    """Order full first CP blocks or adjacent release envelopes in a prefix.

    In a prefix, absent_at is a clock strictly later than any retained first
    CP block. Each adjacent pair of buckets constrains its earlier maximum
    to its later minimum after mapping absent Lots to that clock. Pairwise
    implications express these envelopes using the existing variables,
    so canonical source hints need no auxiliary values.
    """
    count = 0
    for buckets in classes:
        first = [[routes[key][0] for key in keys] for keys in buckets]
        if absent_at is None:
            for earlier, later in pairwise(op for bucket in first for op in bucket):
                model.add(earlier.block_start <= later.block_start)
                count += 1
            continue
        for early_bucket, later_bucket in pairwise(first):
            for earlier in early_bucket:
                for later in later_bucket:
                    retained = later.present
                    if earlier.present is not None:
                        if retained is None:
                            model.add(earlier.present == 1)
                        else:
                            model.add_implication(retained, earlier.present)
                        count += 1
                    ordering = model.add(earlier.block_start <= later.block_start)
                    if retained is not None:
                        ordering.only_enforce_if(retained)
                    count += 1
    return count


def add_lot_month_ordering(model, monthly, classes):
    """Order only the monthly indicators within interchangeable prefix lots."""
    count = 0
    for keys in classes:
        for earlier, later in pairwise(sorted(keys)):
            model.add(monthly[earlier] >= monthly[later])
            count += 1
    return count


def first_resource_time(lot):
    for task in lot.get('routeTasks', ()):
        if _is_resource(task['step']):
            return task.get('blockStart', task['start']) if task['step'].startswith('CP') else task['start']
    return None


def _relabel(value, aliases, memo):
    if not isinstance(value, (dict, list, tuple)):
        return value
    pointer = id(value)
    if pointer in memo:
        return memo[pointer]
    result = value
    if isinstance(value, dict):
        updates = {}
        for name, item in value.items():
            changed = _relabel(item, aliases, memo)
            if changed is not item:
                updates[name] = changed
        key = value.get('lotKey')
        if isinstance(key, str) and key in aliases:
            identity = aliases[key]
            updates.update({field: identity[target] for field, target in (('lotKey', 'key'), ('lotId', 'id'))
                            if field in value})
        key = value.get('key')
        if isinstance(key, str) and key in aliases and ('id' in value or 'routeTasks' in value):
            identity = aliases[key]
            updates.update({field: identity[field] for field in ('key', 'id', 'release') if field in value})
        if updates:
            result = value | updates
    else:
        items = [_relabel(item, aliases, memo) for item in value]
        if any(new is not old for new, old in zip(items, value)):
            result = tuple(items) if isinstance(value, tuple) else items
    memo[pointer] = result
    return result


def canonical_lot_hint(hint, classes):
    """Match the earliest physical route to the first label in each class."""
    if hint is None or not classes:
        return hint
    lots = {lot['key']: lot for lot in hint['lots']}
    aliases = {}
    for keys in classes:
        times = {key: first_resource_time(lots[key]) if key in lots else None for key in keys}
        if any(time is None or not isfinite(time) for time in times.values()):
            continue
        for origin, destination in zip(sorted(keys, key=lambda key: (times[key], key)), keys):
            if origin != destination:
                aliases[origin] = lots[destination]
    return _apply_hint_labels(hint, aliases)


def canonical_month_hint(hint, classes):
    """Move interchangeable complete trajectories to ordered monthly labels."""
    if hint is None or not classes:
        return hint
    lots = {lot['key']: lot for lot in hint['lots']}
    month_start, month_end = hint['start'], hint['monthEnd']

    def monthly(key):
        end = lots[key].get('complete')
        return end is not None and month_start <= end < month_end

    aliases = {}
    for group in classes:
        if not all(key in lots for key in group):
            continue
        keys = sorted(group)
        for origin, destination in zip(sorted(keys, key=lambda key: (not monthly(key), key)), keys):
            if origin != destination:
                aliases[origin] = lots[destination]
    return _apply_hint_labels(hint, aliases)


def _apply_hint_labels(hint, aliases):
    if not aliases:
        return dict(hint)
    memo = {}
    source_fields = {'data', 'wip', 'importDiagnostics'}
    result = {name: value if name in source_fields else _relabel(value, aliases, memo)
              for name, value in hint.items()}
    result['lots'] = sorted(result['lots'], key=lambda lot: lot['key'])
    return result
