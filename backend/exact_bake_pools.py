"""Full BAKE model with capacity pools for interchangeable chambers."""

from collections import defaultdict
from dataclasses import dataclass, field

from exact_bake_resources import (COOLDOWN, MAX_BATCH_LOTS, PROCESSING, WARMUP,
                                  _has_slot, _merge_blocks, _operation_key, _witness_batches)


@dataclass
class _Pool:
    lanes: tuple
    blocks: tuple
    available: bool
    intervals: list = field(default_factory=list)
    demands: list = field(default_factory=list)

    def add(self, interval, demand):
        self.intervals.append(interval)
        self.demands.append(demand)

    def impose(self, model):
        if len(self.intervals) < 2:
            return
        if len(self.lanes) == 1:
            model.add_no_overlap(self.intervals)
        else:
            model.add_cumulative(self.intervals, self.demands, len(self.lanes))


@dataclass
class _Batch:
    operation: object
    selected: object
    resource_end: object
    preferred_lane: str | None
    members: list = field(default_factory=list)
    pools: dict = field(default_factory=dict)


@dataclass
class PooledBakeResources:
    batches: list
    chambers: dict
    warmup: int
    release: int
    pools: list
    original_options: int
    pooled_options: int

    @property
    def resource_ends(self):
        return [batch.resource_end for batch in self.batches]

    @property
    def pool_sizes(self):
        return tuple(sorted(len(pool.lanes) for pool in self.pools))

    def extract(self, solver):
        """Color solved intervals onto physically distinct interchangeable lanes."""
        active = defaultdict(list)
        for batch in self.batches:
            if not solver.value(batch.selected):
                continue
            pool = next(index for index, choice in batch.pools.items() if solver.value(choice))
            begin = solver.value(batch.operation.start)
            finish = solver.value(batch.resource_end)
            active[pool].append((begin, finish, _operation_key(batch.operation), batch))

        result = []
        for index, records in active.items():
            last_end = dict.fromkeys(self.pools[index].lanes, None)
            for begin, finish, key, batch in sorted(records):
                available = [lane for lane, end in last_end.items() if end is None or end <= begin]
                if not available:
                    raise ValueError('Solved BAKE pool cannot be colored onto its chambers')
                lane = batch.preferred_lane if batch.preferred_lane in available else available[0]
                last_end[lane] = finish
                members = [key, *(member for member, choice in batch.members if solver.value(choice))]
                result.append(dict(members=members, chamber=lane, eqp=self.chambers[lane]['eqp'],
                                   recipe=batch.operation.recipe, start=begin,
                                   process_start=begin + self.warmup, release=begin + self.release,
                                   end=finish))
        return sorted(result, key=lambda batch: (batch['start'], batch['chamber']))


def _positive_interval(model, interval):
    size = interval.proto.size
    minimum = size.offset
    for var_index, coefficient in zip(size.vars, size.coeffs):
        domain = model.proto.variables[var_index].domain
        minimum += min(coefficient * domain[0], coefficient * domain[-1])
    return minimum > 0


def _resource_pools(model, chambers, to_ticks, horizon, calendar_intervals):
    classes = defaultdict(list)
    variables = {key: tuple(sorted(calendar_intervals.get(key, ()), key=lambda item: item.index))
                 for key in chambers}
    for lane, chamber in chambers.items():
        appointments = variables[lane]
        # Positive sizes make Cumulative capacity identical to NoOverlap
        # followed by interval coloring. Preserve NoOverlap for unusual
        # zero-size appointments and keep differently pinned windows apart.
        isolated = lane if any(not _positive_interval(model, interval) for interval in appointments) else None
        key = (chamber['available'], tuple(_merge_blocks(chamber, to_ticks, horizon)),
               tuple(interval.index for interval in appointments), isolated)
        classes[key].append(lane)

    pools = []
    for (available, fixed, _, _), lanes in classes.items():
        pool = _Pool(tuple(sorted(lanes)), fixed, available)
        demand = len(lanes)
        for begin, end in fixed:
            interval = model.new_fixed_size_interval_var(begin, end-begin, 'bake_pool_fixed')
            pool.add(interval, demand)
        for interval in variables[lanes[0]]:
            pool.add(interval, demand)
        pools.append(pool)
    return pools


def add_pooled_bake_resources(model, operations, chambers, to_ticks, duration_ticks, horizon,
                              hint=None, *, calendar_intervals=None):
    """Build the full BAKE model without fixed result chamber assignments.

    Chambers may share a pool only with the same availability, effective
    static occupancy and identical movable appointment objects. A model
    consumer must permit recoloring these chambers after solving. Batch
    eligibility must be invariant within each pool, as in production BAKE.
    """
    operations = list(operations)
    calendar_intervals = calendar_intervals or {}
    chamber_by_id = {chamber['id']: chamber for chamber in chambers
                     if chamber['available'] or chamber['id'] in calendar_intervals}
    pools = _resource_pools(model, chamber_by_id, to_ticks, horizon, calendar_intervals)
    warmup = duration_ticks(WARMUP)
    release = duration_ticks(WARMUP + PROCESSING)
    occupied = duration_ticks(WARMUP + PROCESSING + COOLDOWN)
    keys = [_operation_key(op) for op in operations]
    order = {key: index for index, key in enumerate(keys)}
    if len(keys) != len(order):
        raise ValueError('Duplicate BAKE operation key')
    witness_leaders, witness_batches = _witness_batches(hint, dict(zip(keys, operations)), order)
    batches, by_recipe = [], defaultdict(list)
    old_options, pooled_options = 0, 0

    for key, operation in zip(keys, operations):
        present = 1 if operation.present is None else operation.present
        domain = operation.start.proto.domain
        earliest, latest = domain[0], min(domain[-1], horizon - occupied)
        witness_leader = witness_leaders.get(key)
        known = witness_leader is not None
        was_leader = witness_leader == key
        alternatives = []
        for leader, lower, upper in by_recipe[operation.recipe]:
            leader_key = _operation_key(leader.operation)
            if leader_key[0] == key[0] or earliest > upper or latest < lower:
                continue
            member = model.new_bool_var('bake_pool_member')
            model.add(operation.start == leader.operation.start).only_enforce_if(member)
            leader.members.append((key, member))
            alternatives.append(member)
            if known:
                model.add_hint(member, int(witness_leader == leader_key))

        candidate_pools = [index for index, pool in enumerate(pools)
                           if pool.available and _has_slot(pool.blocks, earliest, latest, occupied)]
        if not candidate_pools:
            model.add(sum(alternatives) == present)
            continue

        selected = model.new_bool_var('bake_pool_batch')
        resource_end = model.new_int_var(0, horizon, 'bake_pool_resource_end')
        model.add(sum(alternatives) + selected == present)
        model.add(resource_end == operation.start + occupied).only_enforce_if(selected)
        model.add(resource_end == 0).only_enforce_if(~selected)
        witness = witness_batches.get(key, {})
        preferred_lane = witness.get('chamber')
        batch = _Batch(operation, selected, resource_end, preferred_lane)
        batches.append(batch)
        by_recipe[operation.recipe].append((batch, earliest, latest))

        if known:
            model.add_hint(selected, int(was_leader))
            model.add_hint(resource_end, to_ticks(witness['end']) if was_leader else 0)
        for index in candidate_pools:
            pool = pools[index]
            choice = selected if len(candidate_pools) == 1 else model.new_bool_var('bake_pool_selected')
            batch.pools[index] = choice
            interval = model.new_optional_fixed_size_interval_var(operation.start, occupied, choice, 'bake_pool_run')
            pool.add(interval, 1)
            if known and choice is not selected:
                model.add_hint(choice, int(was_leader and preferred_lane in pool.lanes))
            old_options += len(pool.lanes)
            pooled_options += 1
        if len(candidate_pools) > 1:
            model.add(sum(batch.pools.values()) == selected)

    for batch in batches:
        if batch.members:
            model.add(sum(member for _, member in batch.members) <= (MAX_BATCH_LOTS - 1) * batch.selected)
    for pool in pools:
        pool.impose(model)
    return PooledBakeResources(batches, chamber_by_id, warmup, release, pools, old_options, pooled_options)
