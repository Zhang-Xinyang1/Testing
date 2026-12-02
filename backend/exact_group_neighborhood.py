"""Select directional CP neighborhoods from an audited incumbent."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from math import isfinite

from changeovers import transition
from platforms import card_type_allows, clean_type, dedicated_card_types, normalize_platforms, split_platforms
from scheduler import HOUR, MIN, parse_date


@dataclass(frozen=True)
class GroupNeighborhood:
    cp_keys: frozenset
    target_lots: tuple
    affected_lots: frozenset
    directions: dict
    report: dict


@dataclass(frozen=True)
class _Reservation:
    begin: float
    end: float
    key: tuple | None = None
    state: tuple | None = None


@dataclass(frozen=True)
class _Machine:
    key: str
    group: str
    state: tuple
    reservations: tuple


@dataclass(frozen=True)
class _Target:
    task: dict
    begin: float
    end: float
    weight: float


def _task_key(task):
    return task['lotKey'], task['opIndex']


def _clock(value):
    return value if isinstance(value, (int, float)) else parse_date(value)


def _incumbent_resources(data, schedule, by_machine):
    equipment = {row['id']: row for row in data.get('eqp', ()) if row.get('status') == 'RUN'}
    machines = {}
    for row in schedule['machines']:
        key = row['id']
        if key not in equipment:
            continue
        config = equipment[key]
        fixed = row.get('_blocks')
        if fixed is None:
            fixed = [*(row.get('pm') or ()), *(row.get('reserved') or ()), *(row.get('downtime') or ())]
        reservations = [_Reservation(_clock(begin), _clock(end)) for begin, end in fixed]
        for task in row.get('wip', ()):
            end = _clock(task['end'])
            if end < schedule['start']:
                continue
            card = None if task.get('cardInferred') else task.get('card')
            reservations.append(_Reservation(_clock(task['start']), end, state=(task.get('recipe'), card)))
        for task in by_machine[key]:
            reservations.append(_Reservation(task['blockStart'], task['end'], _task_key(task),
                                             (task['recipe'], task['card'])))
        reservations = tuple(sorted(reservations, key=lambda item: (item.begin, item.end)))
        machines[key] = _Machine(key, config['type'], (config.get('recipe'), config.get('card')), reservations)
    return machines


def _route_data(lots, by_lot, start):
    ready, deadline = {}, {}
    for key, lot in lots.items():
        route = lot.get('routeTasks') or by_lot[key]
        previous = _clock(lot.get('release'))
        if previous is None:
            previous = start
        limit = lot['complete']
        for task in reversed(route):
            if task['step'] == 'QTIME1':
                limit -= task['end'] - task['start']
                continue
            if task['step'].startswith('CP'):
                deadline[(key, task['opIndex'])] = limit
            limit = task.get('blockStart', task['start'])
        for task in route:
            if task['step'].startswith('CP'):
                ready[(key, task['opIndex'])] = max(previous, start)
            previous = task['end']
    return ready, deadline


class _Eligibility:
    def __init__(self, data, machines, lots):
        self.machines = machines
        self.lot_types = {key: frozenset(split_platforms(lot['platform'])) for key, lot in lots.items()}
        self.cards = defaultdict(dict)
        restrictions = dedicated_card_types(data)
        forbidden = {(row['eqp'], row['recipe']) for row in data.get('constraints', ())}
        for row in data.get('recipes', ()):
            recipe = row['recipe']
            for machine in machines.values():
                if (machine.key, recipe) in forbidden:
                    continue
                cards = tuple(card for card in row['cards'] if card_type_allows(restrictions, card, machine.group))
                if cards:
                    self.cards[recipe][machine.key] = cards
        self.cache = {}

    def compatible(self, task, group):
        allowed = self.lot_types[task['lotKey']]
        key = task['recipe'], allowed, group
        if key not in self.cache:
            self.cache[key] = tuple(
                self.machines[machine] for machine in self.cards[task['recipe']]
                if self.machines[machine].group in allowed and self.machines[machine].group == group
            )
        return self.cache[key]


def _fit(machine, task, cards, card_minutes, begin, end, without):
    state = machine.state
    duration = task['end'] - task['start']
    for item in (*machine.reservations, _Reservation(end, end)):
        if item.key is not None and item.key in without:
            continue
        if item.begin > begin:
            prep = min(sum(transition(*state, task['recipe'], card, card_minutes)[1:]) for card in cards) * MIN
            if begin + prep + duration <= min(end, item.begin):
                return begin, prep
        if item.state is not None:
            state = item.state
        begin = max(begin, item.end)
        if begin + duration > end:
            return None
    return None


def _best_fit(eligible, task, group, card_minutes, begin, end, without=()):
    fits = []
    for machine in eligible.compatible(task, group):
        fit = _fit(machine, task, eligible.cards[task['recipe']][machine.key], card_minutes, begin, end, without)
        if fit is not None:
            fits.append(fit)
    return min(fits, key=lambda item: (item[1], item[0]), default=None)


def _pick(rows, count, spread, start, window):
    rows.sort(key=lambda row: (-row[0], row[1]['blockStart'], _task_key(row[1])))
    if not spread:
        return [task for _, task in rows[:count]]
    queues = {}
    for _, task in rows:
        band = int((task['blockStart'] - start) // window)
        queues.setdefault(band, deque()).append(task)
    chosen = []
    while queues and len(chosen) < count:
        for band in tuple(queues):
            queue = queues[band]
            chosen.append(queue.popleft())
            if not queue:
                del queues[band]
            if len(chosen) == count:
                break
    return chosen


def _temporal_weight(task, begin, end, window):
    overlap = min(end, task['end']) - max(begin, task['blockStart'])
    if overlap > 0:
        return overlap / HOUR, True
    if task['blockStart'] >= end:
        return 0, False
    # A flexible run earlier in the same queue can release room through the
    # retained operations that retime before the target. Prefer direct overlap
    # strongly, then rank the earlier candidates by distance and occupied size.
    distance = max(0, begin - task['end'])
    work = min(window, task['end'] - task['blockStart']) / HOUR
    return work / (8 * (1 + distance / window) ** 2), False


def cp_group_moves(incumbent, schedule):
    """Count actual solved cross-group movements with no lot or machine IDs."""
    before = {_task_key(task): task['type'] for task in incumbent['cpTasks']}
    counts = Counter((before[key], task['type']) for task in schedule['cpTasks']
                     if (key := _task_key(task)) in before and before[key] != task['type'])
    return [dict(source=source, target=target, count=count)
            for (source, target), count in sorted(counts.items())]


def directional_group_neighborhood(data, schedule, *, bottleneck='CP-A', bridge='CP-C', relief='CP-B',
                                   size=24, window_hours=24, offset=0, target_count=6, strategy='wait'):
    """Open work from the bottleneck toward slack capacity through a bridge group.

    Calendar and setup estimates rank candidates. The exact neighborhood model
    checks all actual assignments and times and retains every unopened action.
    """
    if (type(size) is not int or type(offset) is not int or type(target_count) is not int
            or size < 1 or offset < 0 or target_count < 1 or not isfinite(window_hours) or window_hours <= 0):
        raise ValueError('Size, time window and target count must be positive and offset nonnegative')
    if strategy not in ('wait', 'deadline', 'spread'):
        raise ValueError('Group neighborhood strategy must be wait, deadline or spread')
    bottleneck, bridge, relief = map(clean_type, (bottleneck, bridge, relief))
    if len({bottleneck, bridge, relief}) != 3:
        raise ValueError('Bottleneck, bridge and relief machine groups must be distinct')
    data = normalize_platforms(data)
    start, end = schedule['start'], schedule['monthEnd']
    window = window_hours * HOUR
    lots = {lot['key']: lot for lot in schedule['lots']
            if lot.get('complete') is not None and isfinite(lot['complete'])}
    by_machine, by_lot = defaultdict(list), defaultdict(list)
    for task in schedule['cpTasks']:
        by_machine[task['machine']].append(task)
        by_lot[task['lotKey']].append(task)
    resources = _incumbent_resources(data, schedule, by_machine)
    eligible = _Eligibility(data, resources, lots)
    ready, deadline = _route_data(lots, by_lot, start)
    card_minutes = data.get('cardSetupMinutes') or {}
    protected = {(record['grace']['lotKey'], record['grace']['opIndex'])
                 for record in schedule.get('borrows', ()) if record.get('grace')}

    late_lots = [key for key, lot in lots.items() if lot['complete'] >= end and by_lot[key]
                 and eligible.lot_types[key] == {bottleneck}]
    def focus_rank(key):
        lot = lots[key]
        wait = max(max(0, task['blockStart'] - ready[_task_key(task)]) for task in by_lot[key])
        gap = (lot['complete'] - end) / max(1, lot['wafer'])
        return (gap, -wait, key) if strategy == 'deadline' else (-wait, gap, key)

    ranked = sorted(late_lots, key=focus_rank)
    if ranked:
        rotate = offset % len(ranked)
        ranked = ranked[rotate:] + ranked[:rotate]
    targets = tuple(ranked[:target_count])
    pressure = defaultdict(list)
    for key in targets:
        lot = lots[key]
        for task in by_lot[key]:
            latest = min(task['blockStart'], end)
            begin = max(ready[_task_key(task)], latest - window)
            if latest <= begin:
                continue
            weight = lot['wafer'] / (1 + (lot['complete'] - end) / window)
            for machine in eligible.compatible(task, bottleneck):
                pressure[machine.key].append(_Target(task, begin, latest, weight))

    def move_window(task):
        key = _task_key(task)
        return (max(start, ready[key] - window / 6, task['blockStart'] - window / 2),
                max(task['end'], min(deadline[key] + window / 6, task['end'] + window / 4)))

    a_candidates = []
    direct_a, idle_a = set(), set()
    for machine, intervals in pressure.items():
        for task in by_machine[machine]:
            key = _task_key(task)
            if key in protected or key not in ready or not eligible.compatible(task, bridge):
                continue
            score = 0.0
            for target in intervals:
                weight, direct = _temporal_weight(task, target.begin, target.end, window)
                if direct:
                    direct_a.add(key)
                    fit = _fit(resources[machine], target.task, eligible.cards[target.task['recipe']][machine],
                               card_minutes, target.begin, target.end, {key})
                    if fit is not None:
                        weight += 2
                score += target.weight * weight
            if score > 0:
                current_fit = _best_fit(eligible, task, bridge, card_minutes, *move_window(task))
                if current_fit is not None:
                    idle_a.add(key)
                    score += 3 if current_fit[1] == 0 else 1
                a_candidates.append((score, task))

    # Keep capacity for each half of the path, and use the bridge selection to
    # cover the same times and compatible C machines as the bottleneck moves.
    first = _pick(a_candidates, max(1, size // 2), strategy == 'spread', start, window)
    bridge_pressure = defaultdict(list)
    for task in first:
        begin, deadline_ms = move_window(task)
        for machine in eligible.compatible(task, bridge):
            bridge_pressure[machine.key].append((task, begin, deadline_ms))
    c_candidates = []
    direct_c, idle_c = set(), set()
    for machine, intervals in bridge_pressure.items():
        for task in by_machine[machine]:
            key = _task_key(task)
            if key in protected or key not in ready or not eligible.compatible(task, relief):
                continue
            score = 0.0
            for moved, begin, last in intervals:
                weight, direct = _temporal_weight(task, begin, last, window)
                if direct:
                    direct_c.add(key)
                    fit = _fit(resources[machine], moved, eligible.cards[moved['recipe']][machine],
                               card_minutes, begin, last, {key})
                    if fit is not None:
                        weight += 2
                score += weight
            if score > 0:
                destination_fit = _best_fit(eligible, task, relief, card_minutes, *move_window(task))
                if destination_fit is not None:
                    idle_c.add(key)
                    score *= 2 if destination_fit[1] == 0 else 1.5
                c_candidates.append((score, task))
    second = _pick(c_candidates, size - len(first), strategy == 'spread', start, window)
    directions = {_task_key(task): (bottleneck, bridge) for task in first}
    directions.update({_task_key(task): (bridge, relief) for task in second})
    moves = []
    for source, target, candidates, selected, direct, idle in (
        (bottleneck, bridge, a_candidates, first, direct_a, idle_a),
        (bridge, relief, c_candidates, second, direct_c, idle_c),
    ):
        keys = {_task_key(task) for task in selected}
        moves.append(dict(source=source, target=target, eligibleCount=len(candidates),
                          selectedCount=len(keys), directOverlapCount=len(keys & direct),
                          estimatedIdleDestinationCount=len(keys & idle)))
    report = dict(strategy=strategy, bottleneck=bottleneck, bridge=bridge, relief=relief,
                  windowHours=window_hours, offset=offset, targetLots=len(targets),
                  exclusiveLateLots=len(late_lots), selectedOperations=len(directions),
                  transitions=moves)
    return GroupNeighborhood(frozenset(directions), targets,
                             frozenset(key[0] for key in directions), directions, report)
