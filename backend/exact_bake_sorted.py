"""Canonical BAKE batches from each Recipe's sorted start-time multiset."""

from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import combinations

from ortools.sat.python import cp_model

from exact_bake_pools import _resource_pools
from exact_bake_resources import COOLDOWN, MAX_BATCH_LOTS, PROCESSING, WARMUP, _has_slot, _operation_key


_BATCH_OFFSETS = [(same, previous, current, int(current == 0))
                  for same in (0, 1) for previous in range(MAX_BATCH_LOTS)
                  for current in [(previous + 1) % MAX_BATCH_LOTS if same else 0]]


@dataclass(frozen=True)
class _ClockWire:
    value: object
    low: int
    high: int
    hint: int | None = None


@dataclass(frozen=True)
class _BatchSlot:
    recipe: str
    clock: _ClockWire
    active: object
    resource_end: object
    pool_choices: dict
    preferred_lane: str | None


@dataclass
class SortedBakeResources:
    operations: list
    slots: list
    chambers: dict
    pools: list
    warmup: int
    release: int
    comparators: int
    pool_options: int

    @property
    def resource_ends(self):
        return [slot.resource_end for slot in self.slots]

    @property
    def pool_sizes(self):
        return tuple(sorted(len(pool.lanes) for pool in self.pools))

    def extract(self, solver):
        """Rebuild original lot-operation membership and color active slots."""
        starts = defaultdict(list)
        for operation in self.operations:
            if operation.present is not None and not _value(solver, operation.present):
                continue
            begin = _value(solver, operation.start)
            starts[operation.recipe, begin].append(_operation_key(operation))
        members = {key: deque(sorted(keys)) for key, keys in starts.items()}
        by_pool = defaultdict(list)
        for index, slot in enumerate(self.slots):
            if not _value(solver, slot.active):
                continue
            pool = next(key for key, enabled in slot.pool_choices.items() if _value(solver, enabled))
            begin = _value(solver, slot.clock.value)
            end = _value(solver, slot.resource_end)
            queue = members[slot.recipe, begin]
            if not queue:
                raise ValueError('A sorted BAKE slot has no lot operations')
            batch = [queue.popleft() for _ in range(min(MAX_BATCH_LOTS, len(queue)))]
            if len({key[0] for key in batch}) != len(batch):
                raise ValueError('A sorted BAKE batch contains the same lot twice')
            by_pool[pool].append((begin, end, index, slot, batch))
        if any(members.values()):
            raise ValueError('Some BAKE operations have no sorted batch slot')

        answer = []
        for pool, active in by_pool.items():
            lane_ends = dict.fromkeys(self.pools[pool].lanes, None)
            for begin, end, _, slot, batch in sorted(active):
                available = [lane for lane, closed in lane_ends.items() if closed is None or closed <= begin]
                if not available:
                    raise ValueError('Sorted BAKE pool cannot be colored onto its chambers')
                lane = slot.preferred_lane if slot.preferred_lane in available else available[0]
                lane_ends[lane] = end
                answer.append(dict(members=batch, chamber=lane, eqp=self.chambers[lane]['eqp'],
                                   recipe=slot.recipe, start=begin, process_start=begin + self.warmup,
                                   release=begin + self.release, end=end))
        return sorted(answer, key=lambda row: (row['start'], row['chamber']))


def _value(solver, value):
    return value if isinstance(value, int) else solver.value(value)


def _add_hint(model, variable, value):
    if value is not None and not isinstance(variable, int):
        model.add_hint(variable, value)


def _clock(model, low, high, hinted):
    valid_hint = hinted if hinted is not None and low <= hinted <= high else None
    if low == high:
        return _ClockWire(low, low, high, low)
    value = model.new_int_var(low, high, '')
    _add_hint(model, value, valid_hint)
    return _ClockWire(value, low, high, valid_hint)


class _SortingNetwork:
    def __init__(self, model, wires, pad):
        self._model = model
        self._real = len(wires)
        size = 1 << (len(wires)-1).bit_length()
        self._wires = wires + [_ClockWire(pad, pad, pad, pad)] * (size-len(wires))
        self.comparators = 0
        self._sort(0, size)

    @property
    def clocks(self):
        return self._wires[:self._real]

    def _sort(self, first, length):
        if length < 2:
            return
        half = length // 2
        self._sort(first, half)
        self._sort(first+half, half)
        self._merge(first, length, 1)

    def _merge(self, first, length, stride):
        doubled = stride * 2
        if doubled >= length:
            self._compare(first, first+stride)
            return
        self._merge(first, length, doubled)
        self._merge(first+stride, length, doubled)
        for left in range(first+stride, first+length-stride, doubled):
            self._compare(left, left+stride)

    def _compare(self, left, right):
        a, b = self._wires[left], self._wires[right]
        if a.high <= b.low:
            return
        if b.high <= a.low:
            self._wires[left], self._wires[right] = b, a
            return
        observations = (a.hint, b.hint) if a.hint is not None and b.hint is not None else ()
        lo = _clock(self._model, min(a.low, b.low), min(a.high, b.high), min(observations, default=None))
        hi = _clock(self._model, max(a.low, b.low), max(a.high, b.high), max(observations, default=None))
        self._model.add_max_equality(hi.value, [a.value, b.value])
        self._model.add(lo.value + hi.value == a.value + b.value)
        self._wires[left], self._wires[right] = lo, hi
        self.comparators += 1


def _same_start(model, left, right):
    if left.high < right.low:
        return 0
    if isinstance(left.value, int) and isinstance(right.value, int):
        return int(left.value == right.value)
    same = model.new_bool_var('bake_same_start')
    model.add(left.value == right.value).only_enforce_if(same)
    model.add(left.value != right.value).only_enforce_if(~same)
    if left.hint is not None and right.hint is not None:
        _add_hint(model, same, int(left.hint == right.hint))
    return same


def _slot_starts(model, clocks):
    # State is the zero-based index in a batch. Equal consecutive times
    # create a new batch precisely after every fourth lot operation.
    offset = 0
    hinted_offset = 0 if clocks[0].hint is not None else None
    yield clocks[0], 1, 1
    for previous, clock in zip(clocks, clocks[1:]):
        same = _same_start(model, previous, clock)
        if isinstance(same, int) and (not same or isinstance(offset, int)):
            offset = (offset + 1) % MAX_BATCH_LOTS if same else 0
            hinted_offset = offset
            yield clock, int(offset == 0), int(offset == 0)
            continue
        before = offset
        offset = model.new_int_var(0, MAX_BATCH_LOTS-1, 'bake_batch_offset')
        active = model.new_bool_var('bake_batch_slot')
        model.add_allowed_assignments([same, before, offset, active], _BATCH_OFFSETS)
        if clock.hint is not None and previous.hint is not None:
            if clock.hint != previous.hint:
                hinted_offset = 0
            elif hinted_offset is not None:
                hinted_offset = (hinted_offset + 1) % MAX_BATCH_LOTS
        else:
            hinted_offset = None
        selected = int(hinted_offset == 0) if hinted_offset is not None else None
        _add_hint(model, offset, hinted_offset)
        _add_hint(model, active, selected)
        yield clock, active, selected


def _archive_times(hint, to_ticks):
    starts, lanes = {}, defaultdict(list)
    for lot in (hint or {}).get('lots', ()):
        for task in lot.get('routeTasks', ()):
            if task.get('step') == 'BAKE':
                starts[lot['key'], task['opIndex']] = to_ticks(task['start'])
    for batch in (hint or {}).get('batches', ()):
        lanes[batch['recipe'], to_ticks(batch['start'])].append(batch['chamber'])
    return starts, {key: deque(sorted(used)) for key, used in lanes.items()}


def _operation_clock(model, operation, latest_start, sentinel, hinted):
    value = operation.start
    lower, upper = ((value, value) if isinstance(value, int) else
                    (value.proto.domain[0], value.proto.domain[-1]))
    upper = min(upper, latest_start)
    present = operation.present
    if isinstance(present, int) and not present:
        return None
    if lower > upper:
        model.add(False if present is None else present == 0)
        return None
    if present is None or isinstance(present, int):
        model.add(value <= upper)
        hinted = hinted if hinted is not None and lower <= hinted <= upper else None
        return _ClockWire(value, lower, upper, hinted)

    domain = cp_model.Domain.from_intervals([(lower, upper), (sentinel, sentinel)])
    wire = model.new_int_var_from_domain(domain, 'bake_optional_clock')
    model.add(wire == sentinel).only_enforce_if(~present)
    model.add(wire == value).only_enforce_if(present)
    model.add(wire <= upper).only_enforce_if(present)
    if hinted != sentinel and (hinted is None or not lower <= hinted <= upper):
        hinted = None
    _add_hint(model, wire, hinted)
    return _ClockWire(wire, lower, sentinel, hinted)


def _real_slot(model, clock, active, hinted, sentinel):
    if sentinel is None or clock.high < sentinel or (isinstance(active, int) and not active):
        return active, hinted
    if clock.low == sentinel:
        return 0, 0
    real_leader = model.new_bool_var('bake_active_slot')
    model.add(clock.value < sentinel).only_enforce_if(real_leader)
    if isinstance(active, int):
        model.add(clock.value == sentinel).only_enforce_if(~real_leader)
    else:
        model.add_implication(real_leader, active)
        model.add(clock.value == sentinel).only_enforce_if(active, ~real_leader)
    if clock.hint == sentinel or hinted == 0:
        hinted = 0
    elif clock.hint is None:
        hinted = None
    _add_hint(model, real_leader, hinted)
    return real_leader, hinted


def _order_lot_bakes(model, operations, release):
    ordered = sorted(operations, key=lambda operation: operation.op_index)
    optional = any(operation.present is not None for operation in ordered)
    pairs = combinations(ordered, 2) if optional else zip(ordered, ordered[1:])
    for before, after in pairs:
        present = [operation.present for operation in (before, after) if operation.present is not None]
        model.add(after.start >= before.start + release).only_enforce_if(*present)


def add_sorted_bake_resources(model, operations, chambers, to_ticks, duration_ticks, horizon,
                              hint=None, *, calendar_intervals=None):
    """Build BAKE with canonical batches and recolorable pools.

    All chambers accept every BAKE Recipe. No output chamber or batch identity
    may be pinned. Operations with the same Recipe/start are split into the
    fewest batches of up to four, keeping all release timestamps and the latest
    chamber end. Absent operations sort after every real start and use no oven.
    Sorting transports scalar starts only, never lot identifiers.
    """
    operations = list(operations)
    keys = {_operation_key(operation) for operation in operations}
    if len(keys) != len(operations):
        raise ValueError('Duplicate BAKE operation key')
    calendar_intervals = calendar_intervals or {}
    chamber_ids = {row['id']: row for row in chambers if row['available'] or row['id'] in calendar_intervals}
    pools = _resource_pools(model, chamber_ids, to_ticks, horizon, calendar_intervals)
    warmup = duration_ticks(WARMUP)
    release = duration_ticks(WARMUP + PROCESSING)
    occupied = duration_ticks(WARMUP + PROCESSING + COOLDOWN)
    latest_start = horizon - occupied
    has_optional = any(operation.present is not None for operation in operations)
    sentinel = latest_start + 1 if has_optional else None
    starts, hint_lanes = _archive_times(hint, to_ticks)
    by_lot, by_recipe = defaultdict(list), defaultdict(list)
    for operation in operations:
        by_lot[operation.lot_key].append(operation)
        hinted = starts.get(_operation_key(operation))
        if hint is not None and operation.present is not None and not isinstance(operation.present, int):
            # A prefix hint retains only batches that began before its cutoff.
            if (operation.recipe, hinted) not in hint_lanes:
                hinted = sentinel
        clock = _operation_clock(model, operation, latest_start, sentinel, hinted)
        if clock is not None:
            by_recipe[operation.recipe].append(clock)
    # A later BAKE of one Lot follows the release from its earlier BAKE, even
    # in a direct test without the normal intervening route constraints.
    for lot_operations in by_lot.values():
        _order_lot_bakes(model, lot_operations, release)

    slots, comparators, option_count = [], 0, 0
    for recipe, clocks in by_recipe.items():
        network = _SortingNetwork(model, clocks, sentinel if sentinel is not None else horizon + 1)
        comparators += network.comparators
        for clock, active, active_hint in _slot_starts(model, network.clocks):
            active, active_hint = _real_slot(model, clock, active, active_hint, sentinel)
            if isinstance(active, int) and not active:
                continue
            candidates = [index for index, pool in enumerate(pools)
                          if pool.available and _has_slot(pool.blocks, clock.low, min(clock.high, latest_start), occupied)]
            if not candidates:
                model.add(active == 0)
                continue
            if isinstance(active, int):
                resource_end = clock.value + occupied
                model.add(resource_end >= 0)
            else:
                resource_end = model.new_int_var(0, horizon, 'bake_sorted_resource_end')
                model.add(resource_end == clock.value + occupied).only_enforce_if(active)
                model.add(resource_end == 0).only_enforce_if(~active)
                if active_hint == 0:
                    _add_hint(model, resource_end, 0)
                if active_hint == 1 and clock.hint is not None:
                    _add_hint(model, resource_end, clock.hint + occupied)

            archived = hint_lanes.get((recipe, clock.hint))
            lane = archived.popleft() if active_hint == 1 and archived else None
            if lane is not None and not any(lane in pools[index].lanes for index in candidates):
                lane = None
            choices = {}
            for index in candidates:
                pool = pools[index]
                selected = (active if len(candidates) == 1 else model.new_bool_var('bake_sorted_pool'))
                if isinstance(selected, int):
                    interval = model.new_fixed_size_interval_var(clock.value, occupied, 'bake_sorted')
                else:
                    interval = model.new_optional_fixed_size_interval_var(clock.value, occupied, selected, 'bake_sorted')
                pool.add(interval, 1)
                choices[index] = selected
                if selected is not active:
                    if active_hint == 0:
                        _add_hint(model, selected, 0)
                    if lane is not None:
                        _add_hint(model, selected, int(lane in pool.lanes))
            if len(candidates) > 1:
                model.add(sum(choices.values()) == active)
            slots.append(_BatchSlot(recipe, clock, active, resource_end, choices, lane))
            option_count += len(candidates)
    for pool in pools:
        pool.impose(model)
    return SortedBakeResources(operations, slots, chamber_ids, pools, warmup, release, comparators, option_count)
