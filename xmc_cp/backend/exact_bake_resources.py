"""CP-SAT constraints for BAKE batch membership and chamber occupancy."""

from collections import defaultdict
from dataclasses import dataclass, field

from scheduler import HOUR


MAX_BATCH_LOTS = 4
WARMUP = 2 * HOUR
PROCESSING = 24 * HOUR
COOLDOWN = 2 * HOUR


def _operation_key(operation):
    return operation.lot_key, operation.op_index


@dataclass
class _Batch:
    operation: object
    selected: object
    resource_end: object
    members: list = field(default_factory=list)
    chambers: dict = field(default_factory=dict)


@dataclass
class BakeResources:
    """BAKE variables and the chamber intervals they represent."""

    batches: list
    chambers: dict
    warmup: int
    release: int

    @property
    def resource_ends(self):
        return [batch.resource_end for batch in self.batches]

    def extract(self, solver):
        result = []
        for batch in self.batches:
            if not solver.value(batch.selected):
                continue
            chamber = next(key for key, selected in batch.chambers.items()
                           if solver.value(selected))
            start = solver.value(batch.operation.start)
            members = [_operation_key(batch.operation)]
            members.extend(key for key, selected in batch.members if solver.value(selected))
            result.append({
                'members': members, 'chamber': chamber, 'eqp': self.chambers[chamber]['eqp'],
                'recipe': batch.operation.recipe, 'start': start,
                'process_start': start + self.warmup, 'release': start + self.release,
                'end': solver.value(batch.resource_end),
            })
        return sorted(result, key=lambda batch: (batch['start'], batch['chamber']))


def _merge_blocks(chamber, to_ticks, horizon):
    blocks = []
    for start, end in sorted([*chamber.get('pm', ()), *chamber.get('reserved', ())]):
        start, end = max(0, to_ticks(start)), min(horizon, to_ticks(end))
        if start >= end:
            continue
        if blocks and start <= blocks[-1][1]:
            blocks[-1] = (blocks[-1][0], max(blocks[-1][1], end))
        else:
            blocks.append((start, end))
    return blocks


def _has_slot(blocks, earliest, latest, duration):
    """Check static bounds before allocating an optional chamber interval."""
    for start, end in blocks:
        if earliest + duration <= start:
            break
        if earliest < end:
            earliest = end
    return earliest <= latest


def _witness_batches(hint, operation_by_key, order):
    if hint is None:
        return {}, {}
    # A lot may visit BAKE twice. Route tasks identify the individual operation.
    witness_members = defaultdict(list)
    for lot in hint.get('lots', ()):
        for task in lot.get('routeTasks', ()):
            key = (lot['key'], task.get('opIndex'))
            if task.get('step') == 'BAKE' and key in operation_by_key:
                witness_members[task['batchId']].append(key)
    witness_leaders, witness_batches = {}, {}
    for batch in hint.get('batches', ()):
        members = witness_members.get(batch['id'])
        if not members:
            continue
        leader = min(members, key=order.__getitem__)
        witness_batches[leader] = batch
        witness_leaders.update((key, leader) for key in members)
    return witness_leaders, witness_batches


def add_bake_resources(model, operations, chambers, to_ticks, duration_ticks, horizon,
                       hint=None, lock_incumbent_batches=False, lock_incumbent_order=False,
                       *, calendar_intervals=None, movable_keys=None, wafer_limit=None):
    """Schedule every present BAKE operation in one same-recipe batch.

    The earliest input operation in each batch represents that batch on its
    chamber. Other members start at the representative's start. The route
    model releases lots after heating and processing, while the chamber also
    remains occupied during cooldown. When a movable set is supplied, only
    those operations can regroup or change chamber. Each touched incumbent
    batch must be entirely movable.
    """
    restricted = lock_incumbent_batches or movable_keys is not None
    if lock_incumbent_order and not restricted:
        raise ValueError('Locking BAKE chamber order requires locked batches')
    movable = set(movable_keys or ())
    keep_order = lock_incumbent_order or movable_keys is not None
    operations = list(operations)
    warmup = duration_ticks(WARMUP)
    release = duration_ticks(WARMUP + PROCESSING)
    occupied = duration_ticks(WARMUP + PROCESSING + COOLDOWN)
    calendar_intervals = calendar_intervals or {}
    chamber_by_id = {chamber['id']: chamber for chamber in chambers
                     if chamber['available'] or chamber['id'] in calendar_intervals}
    blocked = {key: _merge_blocks(chamber, to_ticks, horizon)
               for key, chamber in chamber_by_id.items()}
    intervals = {key: [model.new_fixed_size_interval_var(start, end - start, f'bake_block_{key}_{i}')
                       for i, (start, end) in enumerate(blocks)]
                 + list(calendar_intervals.get(key, ()))
                 for key, blocks in blocked.items()}

    keys = [_operation_key(op) for op in operations]
    order = {key: index for index, key in enumerate(keys)}
    if len(order) != len(keys):
        raise ValueError('Duplicate BAKE operation key')
    witness_leaders, witness_batches = _witness_batches(hint, dict(zip(keys, operations)), order)
    if restricted and any(key not in witness_leaders for key in keys):
        raise ValueError('The incumbent lacks a batch for a modeled BAKE operation')
    if movable - order.keys():
        raise ValueError('Unknown BAKE operation in the movable set')
    if movable and any((key in movable) != (leader in movable)
                       for key, leader in witness_leaders.items()):
        raise ValueError('The BAKE movable set must include each touched batch in full')

    by_recipe = defaultdict(list)
    chamber_order = defaultdict(list)
    batches = []
    for index, (key, operation) in enumerate(zip(keys, operations)):
        present = 1 if operation.present is None else operation.present
        bounded_start = operation.start.proto.domain
        earliest, latest = bounded_start[0], min(bounded_start[-1], horizon - occupied)
        witness_leader = witness_leaders.get(key)
        known = witness_leader is not None
        will_lead = witness_leader == key
        frozen = restricted and key not in movable
        group = (operation.recipe, witness_leader if frozen else None)
        alternatives = []
        for leader_index, leader, lower, upper in by_recipe[group]:
            leader_key = _operation_key(leader.operation)
            if leader_key[0] == key[0] or earliest > upper or latest < lower:
                continue
            selected = model.new_bool_var(f'bake_member_{index}_{leader_index}')
            model.add(operation.start == leader.operation.start).only_enforce_if(selected)
            leader.members.append((key, selected))
            alternatives.append(selected)
            if known:
                model.add_hint(selected, int(witness_leader == leader_key))

        candidate_chambers = [chamber for chamber, blocks in blocked.items()
                              if chamber_by_id[chamber]['available']
                              and _has_slot(blocks, earliest, latest, occupied)]
        witness_batch = witness_batches.get(key)
        if frozen:
            candidate_chambers = ([witness_batch['chamber']]
                                  if will_lead and witness_batch['chamber'] in candidate_chambers
                                  else [])
        if not candidate_chambers:
            model.add(sum(alternatives) == present)
            continue

        selected = model.new_bool_var(f'bake_leader_{index}')
        model.add(sum(alternatives) + selected == present)
        resource_end = model.new_int_var(0, horizon, f'bake_resource_end_{index}')
        model.add(resource_end == operation.start + occupied).only_enforce_if(selected)
        model.add(resource_end == 0).only_enforce_if(selected.negated())
        batch = _Batch(operation, selected, resource_end)
        batches.append(batch)
        by_recipe[group].append((index, batch, earliest, latest))

        if known:
            model.add_hint(selected, int(will_lead))
            model.add_hint(resource_end, to_ticks(witness_batch['end']) if will_lead else 0)
        for chamber in candidate_chambers:
            choice = (selected if len(candidate_chambers) == 1 else
                      model.new_bool_var(f'bake_chamber_{index}_{chamber}'))
            batch.chambers[chamber] = choice
            intervals[chamber].append(model.new_optional_fixed_size_interval_var(
                operation.start, occupied, choice, f'bake_run_{index}_{chamber}'))
            if known and choice is not selected:
                model.add_hint(choice, int(will_lead and witness_batch['chamber'] == chamber))
            if frozen and keep_order:
                chamber_order[chamber].append((witness_batch['start'], batch))
        if len(candidate_chambers) > 1:
            model.add(sum(batch.chambers.values()) == selected)

    quantities = {key: operation.wafers for key, operation in zip(keys, operations)} if wafer_limit is not None else {}
    for batch in batches:
        if wafer_limit is not None:
            model.add(sum(quantities[key] * chosen for key, chosen in batch.members)
                      <= (wafer_limit - batch.operation.wafers) * batch.selected)
        if batch.members:
            model.add(sum(selected for _, selected in batch.members)
                      <= (MAX_BATCH_LOTS - 1) * batch.selected)
    for chamber_intervals in intervals.values():
        if len(chamber_intervals) > 1:
            model.add_no_overlap(chamber_intervals)
    for entries in chamber_order.values():
        ordered = sorted(entries, key=lambda entry: entry[0])
        for (_, previous), (_, current) in zip(ordered, ordered[1:]):
            model.add(previous.resource_end <= current.operation.start)
    return BakeResources(batches, chamber_by_id, warmup, release)
