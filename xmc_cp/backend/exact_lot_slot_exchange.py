"""Propose a route-order exchange between Lots of different quantities."""

from exact_lot_symmetry import _relabel
from scheduler import MIN


def _route(lot):
    return [(task['step'], task['recipe'], task.get('timePerWafer')) for task in lot['routeTasks']]


def _restore_quantities(value, destinations, memo):
    if not isinstance(value, (dict, list, tuple)):
        return value
    pointer = id(value)
    if pointer in memo:
        return memo[pointer]
    if isinstance(value, dict):
        result = {key: _restore_quantities(child, destinations, memo) for key, child in value.items()}
        identity = destinations.get(result.get('lotKey')) if isinstance(result.get('lotKey'), str) else None
        if identity is not None and result.get('kind') == 'cp':
            duration = result['timePerWafer'] * MIN * identity['wafer']
            result.update(wafer=identity['wafer'], week=identity['week'], duration=duration,
                          end=result['start'] + duration)
        if isinstance(result.get('key'), str) and result['key'] in destinations and 'routeTasks' in result:
            lot = destinations[result['key']]
            result.update({field: lot[field] for field in ('wafer', 'week', 'release', 'weeklyDue', 'monthlyDue', 'priority')
                           if field in lot})
            result['complete'] = result['routeTasks'][-1]['end']
        if 'wafers' in result and 'chamber' in result and 'lots' in result:
            result['wafers'] = sum(lot['wafer'] for lot in result['lots'])
    else:
        items = [_restore_quantities(child, destinations, memo) for child in value]
        result = tuple(items) if isinstance(value, tuple) else items
    memo[pointer] = result
    return result


def exchange_route_slots(schedule, first_key, second_key):
    """Exchange discrete positions and keep the original release and quantity.

    A template's clocks can be inconsistent after resizing. It must be replayed
    with the original input before using any time or scoring result.
    """
    lots = {lot['key']: lot for lot in schedule['lots']}
    if first_key == second_key or first_key not in lots or second_key not in lots:
        raise ValueError('Select two distinct Lot rows in the complete schedule')
    first, second = lots[first_key], lots[second_key]
    if any(first[field] != second[field] for field in ('prod', 'platform')) or _route(first) != _route(second):
        raise ValueError('A route slot exchange requires the same product route and platform eligibility')
    if first['wafer'] == second['wafer'] or not first['routeTasks']:
        raise ValueError('The slot exchange requires complete routes with different quantities')
    aliases = {first_key: second, second_key: first}
    destinations = {first_key: first, second_key: second}
    unchanged = {'data', 'wip', 'importDiagnostics'}
    relabel_memo, width_memo = {}, {}
    result = {name: value if name in unchanged else
              _restore_quantities(_relabel(value, aliases, relabel_memo), destinations, width_memo)
              for name, value in schedule.items()}
    result['lots'].sort(key=lambda row: row['key'])
    return result
